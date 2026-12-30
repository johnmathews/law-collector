"""`lawc backfill <source> --reuse-run N`: run a dead backfill again with its stored files.

A backfill of days can die near its end (run 16 of eu_cellar, killed for memory after
98,592 documents). Its files are in the blob store and its `staged_item` rows say which
file belongs to which document, but nothing published it (W48). A rerun with
`--reuse-run N` is an ordinary backfill: a new run, live discovery, fresh metadata, the
collector's own completeness checks, the usual health rules and publish. Only `fetch`
differs (`ReusingCollector`):

- A document run N staged is read from the blob store, with no request, when its new
  reference has the same `source_modified`, URL, language and `accept` as the staged one.
  `accept` is the format: a staged reference holds the format fetched, so a document that
  run N got in its fallback format is asked for again (eu_cellar: Formex, then XHTML).
- Every other document is fetched, and `ReusePlan.fetched` counts why: run N never staged
  it, it changed, either side has no `source_modified`, the format differs, or the stored
  file is missing, damaged, unreadable just now (the store did not answer) or no longer
  matches the hash the source declares.

A reused file is **parsed again** with today's parser and the new reference. The staged
document is read only for when and where its file was fetched. So `retrieved_at` stays the
fetch's own time, and publish's `stale` rule works as for any older copy
(docs/pipeline.md).

Run N may have been killed or cancelled, or have failed (W54). A failed run is judged at
once: `quarantined`, or `blocked` when the source refused a request. Neither publishes
anything. A rerun can end the same way: reuse the rerun then, which staged again what it
took from run N, or run N if that holds more. The retention job keeps a quarantined run's
rows, and a blocked run's until 3 days after its portal was opened again.

Refused before anything is written (`ReuseRefusedError`): an unknown run, another
source's, one that is still going (its status says `running` and the source's run lock is
held), one that finished (it has a verdict or waits for it), one without staged documents
or collected through another route, and a source whose `fetch` reads companion files
(nl_op), which the stored file alone cannot stand in for. The run's row is checked again
under the source's lock when the rerun starts.

The rerun closes run N as abandoned, as any run of the source would. The retention job
(`lawc.runs.jobs.prune_staged_items`) never touches a source whose lock is held, and the
rerun holds it until its publish ends, so run N's rows outlast the rerun.
"""

import logging
from collections import Counter
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field, fields, replace
from datetime import date, datetime
from typing import Any

from sqlalchemy import select

from lawc.blobstore import BlobIntegrityError, BlobNotFoundError, BlobStoreError
from lawc.collectors.base import (
    BaseCollector,
    CollectorError,
    DocRef,
    KnownVersion,
    NormalizedDocument,
    RawSnapshot,
    Route,
    SourceHttp,
)
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import RawSnapshot as RawSnapshotRow
from lawc.db.models import Run, RunKind, RunStatus, RunVerdict, Source
from lawc.db.models.staging import StagedItem, StagedItemKind
from lawc.fetch import HashMismatchError
from lawc.fetch.fetcher import verify_body
from lawc.fetch.result import Integrity
from lawc.pipeline.service import PipelineOutcome, run_pipeline
from lawc.pipeline.verdicts import VerdictProvider
from lawc.runs.jobs import run_lock_held
from lawc.runs.reparse import fetches_companions
from lawc.runs.service import RunEnvironment

log = logging.getLogger("lawc.runs.reuse")

INDEX_BATCH = 5000
"""Staged rows read per query while the index is built."""


class ReuseRefusedError(ValueError):
    """The run's files cannot be reused; the message says why. Nothing was written."""


@dataclass(frozen=True, slots=True)
class _Staged:
    """What the index keeps of one staged document: as little as decides a reuse."""

    item_id: int
    modified: datetime | None
    accept: str | None


@dataclass
class ReusePlan:
    """What a rerun knows of run N, and what it counts. `load` builds the index."""

    env: RunEnvironment
    source_key: str
    run_id: int
    reused: int = 0
    fetched: Counter[str] = field(default_factory=Counter)
    """Documents asked of the source, by reason."""
    _index: dict[str, _Staged] = field(default_factory=dict)

    async def load(self) -> None:
        """Index run N's staged documents by expression id, `INDEX_BATCH` rows a query.

        Called once, under the source's run lock. Checks run N's row again first: nothing
        can have judged or published it since but a run that held the lock."""
        async with self.env.session_factory() as session:
            row = (
                await session.execute(select(Run.status, Run.verdict).where(Run.id == self.run_id))
            ).one()
        if (refusal := _refusal(self.source_key, self.run_id, row.status, row.verdict)) is not None:
            raise CollectorError(refusal)
        accepts: dict[str, str] = {}  # one string per format, not one per document
        last = 0
        while True:
            async with self.env.session_factory() as session:
                rows = (
                    await session.execute(
                        select(
                            StagedItem.id,
                            StagedItem.expression_native_id,
                            StagedItem.ref["source_modified"].astext.label("modified"),
                            StagedItem.ref["accept"].astext.label("accept"),
                        )
                        .where(
                            StagedItem.run_id == self.run_id,
                            StagedItem.kind == StagedItemKind.DOCUMENT,
                            StagedItem.id > last,
                        )
                        .order_by(StagedItem.id)
                        .limit(INDEX_BATCH)
                    )
                ).all()
            if not rows:
                break
            last = rows[-1].id
            for item_id, expression, modified, accept in rows:
                if expression is not None:
                    self._index[expression] = _Staged(
                        item_id=item_id,
                        modified=datetime.fromisoformat(modified) if modified else None,
                        accept=accepts.setdefault(accept, accept) if accept else None,
                    )
        log.info(
            "reusing the stored files of run %d: %d staged documents",
            self.run_id,
            len(self._index),
            extra={"reuse_run": self.run_id, "staged": len(self._index)},
        )

    async def stored(self, ref: DocRef) -> RawSnapshot | None:
        """The stored file of an unmodified document as a fetch of `ref` would give it, or
        None, with the reason counted, when the source must be asked."""
        found = await self._stored(ref)
        if isinstance(found, str):
            self.fetched[found] += 1
            return None
        self.reused += 1
        return found

    async def _stored(self, ref: DocRef) -> RawSnapshot | str:
        staged = self._index.get(ref.expression_native_id or "")
        if staged is None:
            return "not_staged"
        if staged.modified is None or ref.source_modified is None:
            return "undated"
        if staged.modified != ref.source_modified:
            return "changed"
        if staged.accept != ref.accept:
            return "other_format"
        expression = StagedItem.document["expression"]
        async with self.env.session_factory() as session:
            row = (
                await session.execute(
                    select(
                        StagedItem.ref["url"].astext.label("url"),
                        StagedItem.language,
                        StagedItem.raw_sha256,
                        expression["retrieved_at"].astext.label("retrieved_at"),
                        expression["source_url"].astext.label("source_url"),
                        RawSnapshotRow.blob_key,
                        RawSnapshotRow.media_type,
                    )
                    .join(RawSnapshotRow, RawSnapshotRow.sha256 == StagedItem.raw_sha256)
                    .where(StagedItem.id == staged.item_id)
                )
            ).one_or_none()
        if row is None:  # deleted by hand since the index was built
            return "missing"
        if row.url != ref.url or (ref.language is not None and row.language != ref.language):
            return "changed"
        try:
            body = await self.env.blobstore.get(row.raw_sha256)
            checked = verify_body(ref.url or "", body, ref.expected_digests())
        except BlobNotFoundError:
            return "missing"
        except BlobIntegrityError:
            return "damaged"
        except BlobStoreError as error:  # the store did not answer: the source can
            log.warning("a stored file could not be read, so it is fetched: %s", error)
            return "storage_error"
        except HashMismatchError:
            return "hash_mismatch"
        if checked.integrity is Integrity.UNVERIFIED:
            # Hash and size both differ. Fresh from the source that is a stale declaration;
            # for a stored file it means the source has other bytes now.
            return "hash_mismatch"
        return RawSnapshot.from_bytes(
            ref,
            body,
            source_url=row.source_url,
            retrieved_at=datetime.fromisoformat(row.retrieved_at),
            media_type=row.media_type,
            blob_key=row.blob_key,
            integrity=checked.integrity,
        )

    def progress(self) -> dict[str, int]:
        """What the run's progress line adds."""
        return {"reused": self.reused}

    def stats(self) -> dict[str, Any]:
        """The `reuse` key of the rerun's `stats`."""
        return {
            "reuse": {
                "of_run": self.run_id,
                "staged": len(self._index),
                "reused": self.reused,
                "fetched": dict(self.fetched),
            }
        }


def _refusal(key: str, run_id: int, status: RunStatus, verdict: RunVerdict | None) -> str | None:
    """Why a run in this state cannot be reused, or None. One that did not finish (killed,
    cancelled or failed) can: a failed run is quarantined or blocked at once, so nothing of
    it was published."""
    unpublished = (None, RunVerdict.QUARANTINED, RunVerdict.BLOCKED)
    if status is not RunStatus.SUCCEEDED and verdict in unpublished:
        return None
    if verdict is not None:
        return (
            f"run {run_id} is {verdict.value}: only a run that did not finish can be reused. A "
            f"quarantined backfill that did is read again with `lawc reparse {key} --run {run_id} "
            "--all`"
        )
    return (
        f"run {run_id} finished and waits for its verdict: `lawc publish {run_id}` judges "
        "and publishes it"
    )


async def load_reuse(
    env: RunEnvironment, source: RegisteredSource, run_id: int, route: str
) -> ReusePlan:
    """The plan to reuse run `run_id` for a backfill of `source` through `route`, or
    ReuseRefusedError. Writes nothing."""
    if fetches_companions(source.create()):
        msg = (
            f"{source.key} reads more than the document when it fetches one, so a stored "
            "file cannot stand in for a fetch: run the backfill without --reuse-run"
        )
        raise ReuseRefusedError(msg)
    async with env.session_factory() as session:
        row = (
            await session.execute(
                select(Run.status, Run.verdict, Source.key, run_lock_held(Run.source_id))
                .join(Source, Source.id == Run.source_id)
                .where(Run.id == run_id)
            )
        ).one_or_none()
        staged_route = (
            await session.execute(
                select(StagedItem.ref["route"].astext)
                .where(StagedItem.run_id == run_id, StagedItem.kind == StagedItemKind.DOCUMENT)
                .order_by(StagedItem.id)
                .limit(1)
            )
        ).one_or_none()
    if row is None:
        msg = f"there is no run {run_id}"
        raise ReuseRefusedError(msg)
    status, verdict, key, locked = row
    if key != source.key:
        msg = f"run {run_id} is a run of {key}, not of {source.key}"
        raise ReuseRefusedError(msg)
    if (refusal := _refusal(key, run_id, status, verdict)) is not None:
        raise ReuseRefusedError(refusal)
    if status is RunStatus.RUNNING and locked:
        msg = (
            f"run {run_id} is still going: a process holds {source.key}'s run lock. Only a "
            "run that died can be reused"
        )
        raise ReuseRefusedError(msg)
    if staged_route is None:
        msg = f"run {run_id} has no staged documents (the staging retention may have deleted them)"
        raise ReuseRefusedError(msg)
    if staged_route[0] != route:
        msg = f"run {run_id} was collected through route {staged_route[0]}, not {route}"
        raise ReuseRefusedError(msg)
    return ReusePlan(env=env, source_key=key, run_id=run_id)


class ReusingCollector(BaseCollector):
    """The source's collector, with a `fetch` that takes run N's file when it still holds."""

    def __init__(self, inner: BaseCollector, plan: ReusePlan) -> None:
        super().__init__(inner.config, inner.http)
        self.inner = inner
        self.plan = plan

    def routes(self) -> Sequence[Route]:
        return self.inner.routes()

    def discover(self, since: datetime, *, route: str | None = None) -> AsyncIterator[DocRef]:
        msg = "only a backfill reuses a run's files"
        raise CollectorError(msg)

    async def backfill(
        self, start: date, end: date, *, route: str | None = None
    ) -> AsyncIterator[DocRef]:
        await self.plan.load()
        async for ref in self.inner.backfill(start, end, route=route):
            yield ref

    def version_of(self, ref: DocRef) -> KnownVersion | None:
        return self.inner.version_of(ref)

    async def fetch(self, ref: DocRef) -> RawSnapshot:
        stored = await self.plan.stored(ref)
        return stored if stored is not None else await self.inner.fetch(ref)

    def parse(self, raw: RawSnapshot) -> NormalizedDocument:
        return self.inner.parse(raw)

    def declared_schema_version(self, raw: RawSnapshot) -> str | None:
        return self.inner.declared_schema_version(raw)


@dataclass(frozen=True, slots=True)
class _ReusingSource(RegisteredSource):
    plan: ReusePlan = field(compare=False)

    def create(self, http: SourceHttp | None = None) -> BaseCollector:
        return ReusingCollector(RegisteredSource.create(self, http), self.plan)


async def rerun_reusing(
    env: RunEnvironment,
    source: RegisteredSource,
    run_id: int,
    *,
    window: tuple[date, date],
    route: str,
    verdicts: VerdictProvider | None = None,
) -> tuple[PipelineOutcome, dict[str, Any]]:
    """Backfill `source` through `route` as `run_pipeline` does, taking the files of
    unmodified documents from run `run_id`; the outcome and the run's `reuse` stats.

    Raises ReuseRefusedError before anything is written when the run cannot be reused,
    and what `run_pipeline` raises (SourceBusyError, ValueError).
    """
    plan = await load_reuse(env, source, run_id, route)
    wrapped = _ReusingSource(
        **{item.name: getattr(source, item.name) for item in fields(source)}, plan=plan
    )
    outcome = await run_pipeline(
        replace(env, extra_stats=plan.stats, progress=plan.progress),
        wrapped,
        kind=RunKind.BACKFILL,
        window=window,
        route=route,
        verdicts=verdicts,
    )
    return outcome, plan.stats()["reuse"]


__all__ = [
    "ReusePlan",
    "ReuseRefusedError",
    "ReusingCollector",
    "load_reuse",
    "rerun_reusing",
]

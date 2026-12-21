"""`lawc reparse <source> --run N`: re-parse a past run's parse failures from storage (W38).

A parser fix leaves the documents a run failed to parse unpublished, and a rerun would
ask the source again for every document of the window. A re-parse asks nothing: it
replays run N's discovery against the responses already stored, keeps the references
that are not published, pairs each with its stored raw file and parses it with today's
parser. It is a new `backfill` run through `run_pipeline` with run N's route and window,
so it is staged, judged by the usual rules and published only if publishable.

- **No request leaves.** `StoredResponses` is the run's HTTP transport: a GET is answered
  with the body stored for that exact URL (`fetch_state` -> `raw_snapshot` -> the blob
  store); any other request, or a URL with no stored body, raises `NotStoredError` at
  once. It has no network code. A stored body newer than run N's finish is still used,
  and counted and named in `stats["reparse"]["discovery_newer_than_run"]`.
- **Nothing about the source changes.** The run writes no `fetch_state` (`NoFetchState`),
  stores no blob and no `raw_snapshot` row (`ReadOnlyBlobStore`), and counts its fetches
  in a private registry, so `lawc_fetch_*` on `/metrics` never shows them as requests to
  the source. Pacing runs on a virtual clock (`ManualClock`): there is no source to be
  polite to, so the replay takes seconds, not the host's pace.
- **Only the failures.** `StoredDocuments` wraps the source's collector: its backfill
  yields only the references whose `expression_native_id` is not an expression of the
  source already (published rows, never `staged_item`, which expires), and its `fetch`
  builds the `RawSnapshot` from storage: by the hash run N recorded for that expression
  (`stats.failed_snapshots`, then `stats.failed_documents`), else by the collector's
  pairing key (`PairsStoredSnapshots`) over the stored files that nothing published or
  staged refers to, stored no later than run N's finish. No file, or more than one, is a
  `snapshot_missing` or `snapshot_ambiguous` failure, counted and named, never skipped.

Refused before anything is written (`ReparseRefusedError`): an unknown run, a run of
another source, a run that has not finished, one without a window (not a backfill), one
without parse failures, and a re-parse itself. The source's run lock is taken as any run
takes it: a re-parse fails with `SourceBusyError` while another run of the source goes.
"""

import logging
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field, fields, replace
from datetime import UTC, date, datetime
from typing import Any, Protocol, runtime_checkable

import httpx2
from prometheus_client import CollectorRegistry
from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.blobstore import BlobNotFoundError, BlobStore, BlobStoreError, StoredBlob, sha256_hex
from lawc.collectors.base import (
    BaseCollector,
    CollectorError,
    DocRef,
    DocRefKind,
    NoFetchState,
    NormalizedDocument,
    RawSnapshot,
    Route,
    SourceHttp,
    UnknownRouteError,
)
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Expression, FetchState, Run, RunKind, Source, Work
from lawc.db.models import RawSnapshot as RawSnapshotRow
from lawc.db.models.staging import StagedItem
from lawc.fetch import ManualClock
from lawc.fetch.metrics import FetchMetrics
from lawc.pipeline.publish import PublishOutcome
from lawc.pipeline.service import PipelineOutcome, run_pipeline
from lawc.pipeline.verdicts import VerdictProvider
from lawc.runs.service import PARSE_STAGES, DocumentUnavailableError, RunEnvironment, RunOutcome

log = logging.getLogger("lawc.runs.reparse")

REPARSE_OF = "reparse_of"
"""The `run.stats` key naming the run a re-parse re-parsed."""
MAX_NAMED = 1000
"""URLs and documents a re-parse names in its stats, at most, per list."""
SNAPSHOT_MISSING, SNAPSHOT_AMBIGUOUS = "snapshot_missing", "snapshot_ambiguous"


class ReparseRefusedError(ValueError):
    """The run cannot be re-parsed; the message says why. Nothing was written."""


class NotStoredError(Exception):
    """A request the stored responses cannot answer: refused, never sent."""


@runtime_checkable
class PairsStoredSnapshots(Protocol):
    """Optional: a collector that can pair a stored raw file with its reference by a key
    both carry, for a re-parse of failures its run did not record by hash (eu_cellar:
    the Official Journal reference). All pure.

    `stored_snapshot_media_type` is the media type (without parameters) of the files
    worth reading for a key; `stored_snapshot_ref` returns the reference as a fetch of
    that file would have left it (its format hint, say).
    """

    stored_snapshot_media_type: str

    def stored_snapshot_key(self, body: bytes) -> str | None: ...

    def ref_snapshot_key(self, ref: DocRef) -> str | None: ...

    def stored_snapshot_ref(self, ref: DocRef, body: bytes) -> DocRef: ...


# --- run N ----------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class PastRun:
    """What a re-parse reads from run N's row."""

    id: int
    source_id: int
    started_at: datetime
    finished_at: datetime
    route: str | None
    window: tuple[date, date]
    parse_failures: int
    recorded: dict[str, frozenset[str]]
    """expression_native_id -> the raw_sha256 run N recorded for its parse failure."""


def _recorded(stats: dict[str, Any]) -> dict[str, frozenset[str]]:
    pairs: list[tuple[Any, Any]] = []
    for item in stats.get("failed_snapshots") or ():
        if isinstance(item, list) and len(item) == 2:
            pairs.append((item[0], item[1]))
    for item in stats.get("failed_documents") or ():
        if isinstance(item, dict) and item.get("stage") in PARSE_STAGES:
            pairs.append((item.get("expression_native_id"), item.get("raw_sha256")))
    recorded: dict[str, set[str]] = {}
    for expression, sha in pairs:
        if isinstance(expression, str) and isinstance(sha, str):
            recorded.setdefault(expression, set()).add(sha)
    return {expression: frozenset(shas) for expression, shas in recorded.items()}


def _backfill_route(source: RegisteredSource, run_id: int, name: object) -> str | None:
    """The route run N's backfill went through, as `run_pipeline` takes it.

    A backfill started without `--route` records the source's primary route, which may
    not backfill: it went through the collector's own default backfill route, so None.
    (An explicit route that cannot backfill is refused before a run starts.)
    """
    if not isinstance(name, str):
        return None
    try:
        route = source.create().route(name)
    except UnknownRouteError as error:
        msg = f"run {run_id}'s route {name!r} is not a route of {source.key} any more"
        raise ReparseRefusedError(msg) from error
    return route.name if route.backfill else None


async def load_past_run(env: RunEnvironment, source: RegisteredSource, run_id: int) -> PastRun:
    """Run N as a re-parse needs it; ReparseRefusedError when it cannot be re-parsed."""
    async with env.session_factory() as session:
        row = (
            await session.execute(
                select(Run, Source.key)
                .join(Source, Source.id == Run.source_id)
                .where(Run.id == run_id)
            )
        ).one_or_none()
    if row is None:
        msg = f"there is no run {run_id}"
        raise ReparseRefusedError(msg)
    run, key = row
    stats: dict[str, Any] = run.stats or {}
    if key != source.key:
        msg = f"run {run_id} is a run of {key}, not of {source.key}"
        raise ReparseRefusedError(msg)
    if run.finished_at is None:
        msg = f"run {run_id} has not finished; re-parse it once it has"
        raise ReparseRefusedError(msg)
    if stats.get(REPARSE_OF) is not None:
        msg = (
            f"run {run_id} is itself a re-parse of run {stats[REPARSE_OF]}; "
            f"re-parse run {stats[REPARSE_OF]} instead"
        )
        raise ReparseRefusedError(msg)
    window = stats.get("window")
    if not (isinstance(window, list) and len(window) == 2):
        msg = (
            f"run {run_id} has no window: only a backfill's discovery can be replayed "
            "from storage (a daily run's depends on the day it ran)"
        )
        raise ReparseRefusedError(msg)
    failures = stats.get("failures") or {}
    parse_failures = sum(int(failures.get(stage, 0)) for stage in PARSE_STAGES)
    if parse_failures == 0:
        msg = f"run {run_id} has no parse failures: nothing to re-parse"
        raise ReparseRefusedError(msg)
    return PastRun(
        id=run.id,
        source_id=run.source_id,
        started_at=run.started_at,
        finished_at=run.finished_at,
        route=_backfill_route(source, run_id, stats.get("route")),
        window=(date.fromisoformat(window[0]), date.fromisoformat(window[1])),
        parse_failures=parse_failures,
        recorded=_recorded(stats),
    )


# --- storage as the network -------------------------------------------------------- #


class StoredResponses(httpx2.AsyncBaseTransport):
    """An HTTP transport that answers a GET with the body stored for its exact URL.

    The stored body is `fetch_state(source, url).raw_sha256`'s blob, with its
    `raw_snapshot` media type. Any other method, a URL without a stored body, or a blob
    missing from the store raises NotStoredError: nothing is ever sent anywhere. A body
    stored, or a URL fetched, after `not_after` (run N's finish) is still served, and
    counted in `newer` (the first `MAX_NAMED` URLs named in `newer_urls`).
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        source_id: int,
        blobstore: BlobStore,
        not_after: datetime,
    ) -> None:
        self._sessions = session_factory
        self._source_id = source_id
        self._store = blobstore
        self._not_after = not_after
        self.served = 0
        self.newer = 0
        self.newer_urls: list[str] = []

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        if request.method != "GET":
            msg = f"a re-parse sends no requests; refusing {request.method} {url}"
            raise NotStoredError(msg)
        async with self._sessions() as session:
            row = (
                await session.execute(
                    select(
                        RawSnapshotRow.sha256,
                        FetchState.last_fetched_at,
                        RawSnapshotRow.media_type,
                        RawSnapshotRow.created_at,
                    )
                    .join(RawSnapshotRow, RawSnapshotRow.sha256 == FetchState.raw_sha256)
                    .where(FetchState.source_id == self._source_id, FetchState.url == url)
                )
            ).one_or_none()
        if row is None:
            msg = f"no stored response for {url}; a re-parse sends no requests"
            raise NotStoredError(msg)
        sha256, fetched_at, media_type, created_at = row
        try:
            body = await self._store.get(sha256)
        except BlobNotFoundError as error:
            msg = f"the stored response for {url} ({sha256}) is not in the blob store"
            raise NotStoredError(msg) from error
        if fetched_at > self._not_after or created_at > self._not_after:
            self.newer += 1
            if len(self.newer_urls) < MAX_NAMED:
                self.newer_urls.append(url)
        self.served += 1
        headers = {"Content-Type": media_type} if media_type else {}
        return httpx2.Response(200, content=body, headers=headers, request=request)


class ReadOnlyBlobStore:
    """A blob store that reads and never writes: `put` of bytes already stored returns
    them (`created` false, as a repeated write would); of new bytes it raises."""

    def __init__(self, inner: BlobStore) -> None:
        self._inner = inner

    def key_for(self, sha256: str) -> str:
        return self._inner.key_for(sha256)

    async def put(self, data: bytes, *, content_type: str | None = None) -> StoredBlob:
        stored = await self._inner.head(sha256_hex(data))
        if stored is None:
            msg = "a re-parse stores nothing: refusing bytes that are not stored already"
            raise BlobStoreError(msg)
        return stored

    async def head(self, sha256: str) -> StoredBlob | None:
        return await self._inner.head(sha256)

    async def get(self, sha256: str) -> bytes:
        return await self._inner.get(sha256)


# --- the failures, from storage ------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class _Stored:
    sha256: str
    blob_key: str
    media_type: str | None
    created_at: datetime


@dataclass
class ReparsePlan:
    """What a re-parse knows and counts, shared by every collector the run creates."""

    env: RunEnvironment
    past: PastRun
    transport: StoredResponses
    by_recorded_hash: int = 0
    by_key: int = 0
    missing: int = 0
    ambiguous: int = 0
    already_published: int = 0
    withdrawals_skipped: int = 0
    candidates: int | None = None
    keyless_candidates: int = 0
    unpaired: list[dict[str, str | None]] = field(default_factory=list)
    _index: dict[str, list[_Stored]] | None = None

    async def published(self) -> set[str]:
        """The expression ids the source has: published rows, tombstoned ones too."""
        async with self.env.session_factory() as session:
            found = await session.scalars(
                select(Expression.native_id)
                .join(Work, Work.id == Expression.work_id)
                .where(Work.source_id == self.past.source_id, Expression.native_id.is_not(None))
            )
            return {value for value in found if value is not None}

    async def _row(self, sha256: str) -> _Stored | None:
        async with self.env.session_factory() as session:
            row = await session.get(RawSnapshotRow, sha256)
        if row is None:
            return None
        return _Stored(row.sha256, row.blob_key, row.media_type, row.created_at)

    async def _key_index(self, pairs: PairsStoredSnapshots) -> dict[str, list[_Stored]]:
        """The stored files nothing published or staged refers to, stored no later than
        run N's finish, of the collector's media type, by pairing key. Built once."""
        if self._index is not None:
            return self._index
        media = pairs.stored_snapshot_media_type.lower()
        async with self.env.session_factory() as session:
            rows = (
                await session.scalars(
                    select(RawSnapshotRow)
                    .where(
                        RawSnapshotRow.created_at <= self.past.finished_at,
                        RawSnapshotRow.media_type.is_not(None),
                        RawSnapshotRow.media_type.ilike(f"{media}%"),
                        ~exists().where(Expression.raw_sha256 == RawSnapshotRow.sha256),
                        ~exists().where(StagedItem.raw_sha256 == RawSnapshotRow.sha256),
                    )
                    .order_by(RawSnapshotRow.created_at, RawSnapshotRow.sha256)
                )
            ).all()
        index: dict[str, list[_Stored]] = {}
        keyless = 0
        for row in rows:
            if (row.media_type or "").split(";")[0].strip().lower() != media:
                continue
            try:
                body = await self.env.blobstore.get(row.sha256)
            except BlobNotFoundError:
                keyless += 1
                continue
            key = pairs.stored_snapshot_key(body)
            if key is None:
                keyless += 1
                continue
            index.setdefault(key, []).append(
                _Stored(row.sha256, row.blob_key, row.media_type, row.created_at)
            )
        self.candidates = sum(len(files) for files in index.values()) + keyless
        self.keyless_candidates = keyless
        self._index = index
        log.info(
            "re-parse: %d stored files by key, %d without one",
            self.candidates - keyless,
            keyless,
            extra={"run_id": self.past.id},
        )
        return index

    def _unavailable(self, ref: DocRef, stage: str, reason: str) -> DocumentUnavailableError:
        if stage == SNAPSHOT_MISSING:
            self.missing += 1
        else:
            self.ambiguous += 1
        if len(self.unpaired) < MAX_NAMED:
            self.unpaired.append(
                {
                    "native_id": ref.native_id,
                    "expression_native_id": ref.expression_native_id,
                    "stage": stage,
                }
            )
        return DocumentUnavailableError(stage, reason)

    async def snapshot(self, inner: BaseCollector, ref: DocRef) -> RawSnapshot:
        """The stored raw snapshot of `ref`, or DocumentUnavailableError naming why not."""
        pairs = inner if isinstance(inner, PairsStoredSnapshots) else None
        recorded = self.past.recorded.get(ref.expression_native_id or "")
        stored: _Stored | None
        if recorded:
            if len(recorded) > 1:
                shas = ", ".join(sorted(recorded))
                reason = f"run {self.past.id} recorded {len(recorded)} raw files for it: {shas}"
                raise self._unavailable(ref, SNAPSHOT_AMBIGUOUS, reason)
            [sha256] = recorded
            stored = await self._row(sha256)
            how = "by_recorded_hash"
            if stored is None:
                reason = f"run {self.past.id} recorded raw file {sha256}, which is not stored"
                raise self._unavailable(ref, SNAPSHOT_MISSING, reason)
        elif pairs is not None:
            key = pairs.ref_snapshot_key(ref)
            if key is None:
                reason = "no raw file recorded for it, and the reference gives no pairing key"
                raise self._unavailable(ref, SNAPSHOT_MISSING, reason)
            found = (await self._key_index(pairs)).get(key, [])
            if not found:
                reason = f"no stored raw file has its key {key}"
                raise self._unavailable(ref, SNAPSHOT_MISSING, reason)
            if len(found) > 1:
                shas = ", ".join(item.sha256 for item in found)
                reason = f"{len(found)} stored raw files have its key {key}: {shas}"
                raise self._unavailable(ref, SNAPSHOT_AMBIGUOUS, reason)
            [stored] = found
            how = "by_key"
        else:
            reason = (
                f"run {self.past.id} recorded no raw file for it, and {inner.config.key} "
                "has no pairing key"
            )
            raise self._unavailable(ref, SNAPSHOT_MISSING, reason)
        try:
            body = await self.env.blobstore.get(stored.sha256)
        except BlobNotFoundError:
            reason = f"raw file {stored.sha256} is not in the blob store"
            raise self._unavailable(ref, SNAPSHOT_MISSING, reason) from None
        if how == "by_key":
            self.by_key += 1
        else:
            self.by_recorded_hash += 1
        retrieved_at = stored.created_at
        if retrieved_at.tzinfo is None:  # pragma: no cover - the column has a timezone
            retrieved_at = retrieved_at.replace(tzinfo=UTC)
        return RawSnapshot.from_bytes(
            pairs.stored_snapshot_ref(ref, body) if pairs is not None else ref,
            body,
            source_url=ref.url or "",
            retrieved_at=retrieved_at,
            media_type=stored.media_type,
            blob_key=stored.blob_key,
        )

    def stats(self) -> dict[str, Any]:
        """The keys a re-parse adds to its run's `stats`."""
        return {
            REPARSE_OF: self.past.id,
            "reparse": {
                "of_run": self.past.id,
                "by_recorded_hash": self.by_recorded_hash,
                "by_key": self.by_key,
                "missing": self.missing,
                "ambiguous": self.ambiguous,
                "unpaired": self.unpaired,
                "already_published": self.already_published,
                "withdrawals_skipped": self.withdrawals_skipped,
                "candidates": self.candidates,
                "keyless_candidates": self.keyless_candidates,
                "discovery_served": self.transport.served,
                "discovery_newer_than_run": {
                    "count": self.transport.newer,
                    "urls": self.transport.newer_urls,
                },
            },
        }


@dataclass(frozen=True, slots=True)
class ReparseOutcome:
    """The re-parse run as the pipeline left it, plus what `stats` adds about the re-parse."""

    pipeline: PipelineOutcome
    reparse: dict[str, Any]

    @property
    def run(self) -> RunOutcome:
        return self.pipeline.run

    @property
    def publish(self) -> PublishOutcome:
        return self.pipeline.publish

    def summary(self) -> dict[str, Any]:
        """The pipeline's summary plus `reparse_of` and `reparse`, as JSON values."""
        return {**self.pipeline.summary(), **self.reparse}


class StoredDocuments(BaseCollector):
    """The source's collector, re-parsing from storage: its backfill yields only what the
    source has not published, its fetch reads the stored file, its parse is the real one."""

    def __init__(self, inner: BaseCollector, plan: ReparsePlan) -> None:
        super().__init__(inner.config, inner.http)
        self.inner = inner
        self.plan = plan

    def routes(self) -> Sequence[Route]:
        return self.inner.routes()

    def discover(self, since: datetime, *, route: str | None = None) -> AsyncIterator[DocRef]:
        msg = "a re-parse replays a backfill's discovery only"
        raise CollectorError(msg)

    async def backfill(
        self, start: date, end: date, *, route: str | None = None
    ) -> AsyncIterator[DocRef]:
        published = await self.plan.published()
        async for ref in self.inner.backfill(start, end, route=route):
            if ref.kind is DocRefKind.WITHDRAWN:
                self.plan.withdrawals_skipped += 1
            elif ref.expression_native_id is not None and ref.expression_native_id in published:
                self.plan.already_published += 1
            else:
                yield ref

    async def fetch(self, ref: DocRef) -> RawSnapshot:
        return await self.plan.snapshot(self.inner, ref)

    def parse(self, raw: RawSnapshot) -> NormalizedDocument:
        return self.inner.parse(raw)

    def declared_schema_version(self, raw: RawSnapshot) -> str | None:
        return self.inner.declared_schema_version(raw)


@dataclass(frozen=True, slots=True)
class _ReparseSource(RegisteredSource):
    plan: ReparsePlan = field(compare=False)

    def create(self, http: SourceHttp | None = None) -> BaseCollector:
        return StoredDocuments(RegisteredSource.create(self, http), self.plan)


# --- the command -------------------------------------------------------------------- #


async def reparse_run(
    env: RunEnvironment,
    source: RegisteredSource,
    run_id: int,
    *,
    verdicts: VerdictProvider | None = None,
) -> ReparseOutcome:
    """Re-parse run `run_id`'s parse failures from storage as a new run of `source`.

    Raises ReparseRefusedError before anything is written when the run cannot be
    re-parsed, and what `run_pipeline` raises (SourceBusyError while another run of the
    source holds its lock). `verdicts` is `run_pipeline`'s (default: the health rules).
    """
    past = await load_past_run(env, source, run_id)
    transport = StoredResponses(
        env.session_factory, past.source_id, env.blobstore, past.finished_at
    )
    plan = ReparsePlan(env=env, past=past, transport=transport)
    replay = replace(
        env,
        blobstore=ReadOnlyBlobStore(env.blobstore),
        transport=transport,
        clock=ManualClock(),  # virtual time: no source to pace for
        fetch_state_store=NoFetchState(),
        fetch_metrics=FetchMetrics(CollectorRegistry()),  # never on /metrics
        extra_stats=plan.stats,
    )
    wrapped = _ReparseSource(
        **{item.name: getattr(source, item.name) for item in fields(source)}, plan=plan
    )
    log.info(
        "re-parsing run %d of %s from storage",
        past.id,
        source.key,
        extra={"source": source.key, "run_id": past.id, "route": past.route},
    )
    outcome = await run_pipeline(
        replay,
        wrapped,
        kind=RunKind.BACKFILL,
        window=past.window,
        route=past.route,
        verdicts=verdicts,
    )
    return ReparseOutcome(pipeline=outcome, reparse=plan.stats())


__all__ = [
    "MAX_NAMED",
    "REPARSE_OF",
    "SNAPSHOT_AMBIGUOUS",
    "SNAPSHOT_MISSING",
    "NotStoredError",
    "PairsStoredSnapshots",
    "PastRun",
    "ReadOnlyBlobStore",
    "ReparseOutcome",
    "ReparsePlan",
    "ReparseRefusedError",
    "StoredDocuments",
    "StoredResponses",
    "load_past_run",
    "reparse_run",
]

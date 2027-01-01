"""The daily copies in `fetch_copy`: writing them, and which ones a source has (W4).

A source with `collect_only = true` is asked every day and publishes nothing
(`lawc.runs.collect_only`). `Copying` is what such a run hands to `run_source`: the store of its
fetch state, which also writes one row for each request. `copies_of` lists a source's copies, and
`answers_of` gives all answers of one. docs/collectors.md §6.6.
"""

import logging
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, Uuid, case, cast, func, or_, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.blobstore import BlobStore, BlobStoreError, StoredBlob
from lawc.collectors.base import BaseCollector, DocRef, Fetched
from lawc.collectors.base import RawSnapshot as RawFile
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import FetchOutcome as DbFetchOutcome
from lawc.db.models import RawSnapshot, Run, RunKind, RunStatus, RunVerdict, Source
from lawc.db.models.copies import FetchCopy
from lawc.fetch import ExpectedDigests, FetchOutcome, FetchResult, HashMismatchError
from lawc.fetch.fetcher import verify_body
from lawc.fetch.result import Integrity, Verification
from lawc.runs.fetch_state import DbFetchState

log = logging.getLogger("lawc.runs")

COPIES = "copies"
"""The `run.stats` key of a run that only keeps copies, from its first moment on. Nothing judges,
publishes or reads such a run as one that publishes."""
READ_COPIES = "read_copies"
"""The `run.stats` key of a run that read a copy later (`lawc.runs.read_copies`): an ordinary run
of the pipeline, which says what it read."""

_ANSWERS = (
    DbFetchOutcome.OK,
    DbFetchOutcome.NOT_MODIFIED,
    DbFetchOutcome.NOT_FOUND,
    DbFetchOutcome.GONE,
    DbFetchOutcome.NO_CONTENT,
)
_NOT_ACCEPTABLE = 406
"""The portal has no file in the format asked for. The fetch layer counts it as an `error`."""


def is_answer(row: Any = FetchCopy) -> ColumnElement[bool]:
    """Whether the portal answered: with a file, or by saying that there is none. Any other
    outcome says nothing about the document, so the copy lacks it."""
    return or_(row.outcome.in_(_ANSWERS), func.coalesce(row.status, 0) == _NOT_ACCEPTABLE)


_BEST_FIRST = (case((is_answer(), 0), else_=1), FetchCopy.run_id.desc())
"""For the rows of several runs for one request."""


def hash_of(request_key: str) -> ColumnElement[uuid.UUID]:
    """`fetch_copy.request_hash` of a request, as Postgres computes it."""
    return cast(func.md5(request_key), Uuid)


# --- what one run keeps ------------------------------------------------------------------ #


class Copying(DbFetchState):
    """One run that keeps copies: its fetch state, a row for each request, and its end.

    `goes_on_from` names the runs whose answers it takes over, the newest first. `began` is when
    the first of those started.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        source_id: int,
        blobstore: BlobStore,
        *,
        primary: bool,
        goes_on_from: Sequence[int] = (),
        began: datetime | None = None,
    ) -> None:
        super().__init__(session_factory, source_id)
        self._store = blobstore
        self._primary = primary
        self.goes_on_from = tuple(goes_on_from)
        self.began = began
        self.run_id = 0
        self.taken_over: set[str] = set()
        self.stats: dict[str, Any] = {}

    async def starts(self, session: AsyncSession, run: Run) -> None:
        """Say on the run's row what it is, in the transaction that writes the row: a run that is
        killed never writes its end."""
        await session.refresh(run, ["started_at"])
        self.run_id, self.began = run.id, self.began or run.started_at
        self.stats = {"goes_on_from": list(self.goes_on_from), "began": self.began.isoformat()}
        run.stats = {**run.stats, COPIES: self.stats}

    async def _write(self, session: AsyncSession, result: FetchResult) -> None:
        await super()._write(session, result)
        file = result.blob.sha256 if result.ok and result.blob is not None else None
        new = pg_insert(FetchCopy).values(
            run_id=self.run_id,
            source_id=self._source_id,
            fetched_at=result.fetched_at,
            status=self._status(result),
            outcome=DbFetchOutcome(result.outcome.value),
            request_key=result.request_key,
            raw_sha256=file,
            media_type=result.content_type if file is not None else None,
        )
        await session.execute(
            new.on_conflict_do_update(
                index_elements=[FetchCopy.run_id, FetchCopy.request_hash],
                set_={
                    name: new.excluded[name]
                    for name in ("fetched_at", "status", "outcome", "raw_sha256", "media_type")
                },
                # The later answer counts, and a failed try never replaces an answer.
                where=or_(is_answer(new.excluded), ~is_answer()),
            ).inline()
        )

    async def fetch(self, collector: BaseCollector, ref: DocRef) -> RawFile:
        """The collector's own `fetch`, which gets the answers that an earlier run has. Lists are
        asked again, as they are requested outside of this."""
        if not self.goes_on_from:
            return await collector.fetch(ref)
        collector.http.kept = self._kept
        try:
            return await collector.fetch(ref)
        finally:
            collector.http.kept = None

    async def _kept(self, url: str, key: str, expected: ExpectedDigests | None) -> Fetched | None:
        """An earlier run's answer, or None when the portal has to be asked: there is none, or its
        file is missing, damaged or not the one that the source declares now."""
        async with self._sessions() as session:
            found = await answer_to(session, self.goes_on_from, key)
        if found is None or not found.is_answer:
            return None
        try:
            had = await found.fetched(self._store, url, expected)
        except (BlobStoreError, HashMismatchError) as error:
            log.warning("an answer of run %d is asked for again: %s", found.row.run_id, error)
            return None
        if had.result.integrity is Integrity.UNVERIFIED:  # the source has another file by now
            return None
        self.taken_over.add(key)
        return had

    def progress(self) -> dict[str, int]:
        """What the run's progress line adds."""
        return {"taken over": len(self.taken_over)}

    async def ended(
        self,
        *,
        succeeded: bool,
        failures: Mapping[str, int],
        without_file: int,
        late: bool,
    ) -> dict[str, Any]:
        """The `copies` entry of the run's stats: whether its copy is complete, and why not."""
        files = (
            select(func.count(), func.coalesce(func.sum(RawSnapshot.size_bytes), 0))
            .select_from(RawSnapshot)
            .join(Run, Run.id == self.run_id)
            .where(
                RawSnapshot.created_at >= Run.started_at,
                RawSnapshot.sha256.in_(
                    select(FetchCopy.raw_sha256).where(FetchCopy.run_id == self.run_id)
                ),
            )
        )
        async with self._sessions() as session:
            requests, failed = (
                await session.execute(
                    select(func.count(), func.count().filter(~is_answer())).where(
                        FetchCopy.run_id == self.run_id
                    )
                )
            ).one()
            new_files, new_bytes = (await session.execute(files)).one()
        why = []
        if not succeeded:
            why.append("the run did not reach its end")
        if failed:
            why.append(f"{failed} request{'' if failed == 1 else 's'} got no answer")
        if count := sum(failures.values()):
            stages = ", ".join(f"{stage} {n}" for stage, n in sorted(failures.items()))
            why.append(f"{count} document{'' if count == 1 else 's'} failed ({stages})")
        if not self._primary:
            why.append("only the primary route lists everything, and it took another route")
        if late:
            why.append("its --since is later than the start that was due")
        self.stats = {
            **self.stats,
            "complete": not why,
            "why": why,
            "requests": requests,
            "failed": failed,
            "without_file": without_file,
            "new_files": new_files,
            "new_bytes": int(new_bytes),
            "taken_over": len(self.taken_over),
        }
        return self.stats


# --- the copies that a source has ---------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class Copy:
    """One run that kept copies, in the order of their ids."""

    run_id: int
    status: RunStatus
    started_at: datetime
    began: datetime
    """When the first run of this copy started: what it got then can be as old as that."""
    day: date
    """The day that the copy is of: that of the run's start, in the source's time zone."""
    since: datetime | None
    route: str | None
    complete: bool
    goes_on_from: tuple[int, ...]

    @property
    def runs(self) -> tuple[int, ...]:
        """The runs whose rows make this copy, the newest first."""
        return (self.run_id, *self.goes_on_from)


def day_in(source: RegisteredSource, at: datetime) -> date:
    """The day of a moment in the source's own time zone, as its schedule names it."""
    return at.astimezone(ZoneInfo(source.config.schedule.timezone)).date()


async def copies_of(session: AsyncSession, source: RegisteredSource) -> list[Copy]:
    """Every run of the source that kept copies, the oldest first: about one row a day."""
    found = await session.execute(
        select(
            Run.id,
            Run.status,
            Run.started_at,
            Run.stats[COPIES].label("copies"),
            Run.stats["since"].astext.label("since"),
            Run.stats["route"].astext.label("route"),
        )
        .join(Source, Source.id == Run.source_id)
        .where(Source.key == source.key, Run.stats.has_key(COPIES))
        .order_by(Run.id)
    )
    return [
        Copy(
            run_id=row.id,
            status=row.status,
            started_at=row.started_at,
            began=(
                datetime.fromisoformat(row.copies["began"])
                if row.copies.get("began")
                else row.started_at
            ),
            day=day_in(source, row.started_at),
            since=datetime.fromisoformat(row.since) if row.since else None,
            route=row.route,
            complete=bool(row.copies.get("complete")),
            goes_on_from=tuple(row.copies.get("goes_on_from") or ()),
        )
        for row in found
    ]


@dataclass(frozen=True, slots=True)
class StoredAnswer:
    """What a copy has for one request."""

    row: FetchCopy
    is_answer: bool
    media_type: str | None
    blob_key: str | None

    async def fetched(
        self, store: BlobStore, url: str, expected: ExpectedDigests | None
    ) -> Fetched:
        """The answer as it came, at the time it came, with its file from the store. Raises what
        the store raises for a file that is missing or damaged, and HashMismatchError."""
        row, body, blob = self.row, None, None
        checked = Verification(Integrity.NONE)
        if row.raw_sha256 is not None:
            body = await store.get(row.raw_sha256)
            checked = verify_body(url, body, expected)
            key = self.blob_key or store.key_for(row.raw_sha256)
            blob = StoredBlob(row.raw_sha256, key, len(body), created=False)
        said = f"HTTP {row.status}" if row.status is not None else "no answer came"
        return Fetched(
            FetchResult(
                url=url,
                final_url=url,
                outcome=FetchOutcome(row.outcome.value),
                status=row.status,
                reason=f"{said} ({row.outcome.value}), as run {row.run_id} recorded it",
                attempts=0,
                fetched_at=row.fetched_at,
                blob=blob,
                body=body,
                content_type=self.media_type,
                sha512=checked.sha512,
                integrity=checked.integrity,
                mismatch=checked.mismatch,
                request_key=row.request_key,
            ),
            body,
        )


async def answer_to(
    session: AsyncSession, runs: Sequence[int], request_key: str
) -> StoredAnswer | None:
    """What the runs of a copy (`Copy.runs`) got for one request: an answer before a failed try,
    then the newest. None when none of them asked it."""
    found = (
        await session.execute(
            select(
                FetchCopy,
                is_answer(),
                func.coalesce(FetchCopy.media_type, RawSnapshot.media_type),
                RawSnapshot.blob_key,
            )
            .outerjoin(RawSnapshot, RawSnapshot.sha256 == FetchCopy.raw_sha256)
            .where(FetchCopy.run_id.in_(runs), FetchCopy.request_hash == hash_of(request_key))
            .order_by(*_BEST_FIRST)
            .limit(1)
        )
    ).one_or_none()
    return None if found is None else StoredAnswer(*found)


async def answers_of(session: AsyncSession, runs: Sequence[int]) -> list[FetchCopy]:
    """The whole copy that `runs` made (`Copy.runs`): one row for each request, with its file or
    with the reason that it has none. An answer counts before a failed try, then the newest."""
    chosen = (
        select(FetchCopy)
        .ext(distinct_on(FetchCopy.request_hash))
        .where(FetchCopy.run_id.in_(runs))
        .order_by(FetchCopy.request_hash, *_BEST_FIRST)
    )
    return list(await session.scalars(chosen))


async def start_after_copies(
    session: AsyncSession, source: RegisteredSource
) -> tuple[datetime | None, datetime | None]:
    """When the last complete copy began, and where the discovery of the first copy started.

    The next discovery goes on from the first, or reads the days of the second again while no copy
    is complete. For a source that only keeps copies all of them count, and for one that publishes
    those that were read and published. None without one."""
    began: list[datetime] = []
    starts: list[datetime] = []
    if source.config.collect_only:
        copies = await copies_of(session, source)
        began = [copy.began for copy in copies if copy.complete]
        starts = [copy.since for copy in copies if copy.since is not None]
    else:
        readings = await session.scalars(
            select(Run.stats[READ_COPIES])
            .join(Source, Source.id == Run.source_id)
            .where(
                Source.key == source.key,
                Run.kind == RunKind.BACKFILL,
                Run.verdict == RunVerdict.PUBLISHABLE,
                Run.stats.has_key(READ_COPIES),
            )
            .order_by(Run.id)
        )
        for reading in readings:
            if reading["complete"]:
                began.append(datetime.fromisoformat(reading["began"]))
            if reading["since"]:
                starts.append(datetime.fromisoformat(reading["since"]))
    return max(began, default=None), next(iter(starts), None)


def kept_copies(stats: Mapping[str, Any]) -> bool:
    """Whether a run with these stats only kept copies: it has no verdict, and needs none."""
    return COPIES in stats


def what_to_do(source_key: str) -> str:
    """For a refusal to publish, release or parse again a run that only kept copies."""
    return (
        "it kept daily copies and read none of them, so there is nothing to judge or publish. "
        f"When the source has its reader, `lawc read-copies {source_key}` reads them"
    )


__all__ = [
    "COPIES",
    "READ_COPIES",
    "Copy",
    "Copying",
    "StoredAnswer",
    "answer_to",
    "answers_of",
    "copies_of",
    "day_in",
    "hash_of",
    "is_answer",
    "kept_copies",
    "start_after_copies",
    "what_to_do",
]

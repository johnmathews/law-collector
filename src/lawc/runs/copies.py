"""The daily copies in `fetch_copy`: writing them, and which ones a source has (W4).

A source with `collect_only = true` is asked every day and publishes nothing
(`lawc.runs.collect_only`). `Copying` is what such a run hands to `run_source`: the store of its
fetch state, which also writes one row for each request. `copies_of` lists a source's copies, and
`answers_of` gives all answers of one. docs/collectors.md §6.6.
"""

import logging
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from types import MappingProxyType
from typing import Any
from zoneinfo import ZoneInfo

import httpx2
from sqlalchemy import ColumnElement, Uuid, and_, case, cast, func, or_, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.blobstore import BlobStore, BlobStoreError, StoredBlob
from lawc.collectors.base import BaseCollector, DocRef, Fetched, Usable
from lawc.collectors.base import RawSnapshot as RawFile
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import FetchOutcome as DbFetchOutcome
from lawc.db.models import RawSnapshot, Run, RunKind, RunStatus, RunVerdict, Source
from lawc.db.models.copies import FetchCopy
from lawc.fetch import ExpectedDigests, FetchOutcome, FetchResult, HashMismatchError
from lawc.fetch.clock import Clock, SystemClock
from lawc.fetch.errors import FetchStoppedError
from lawc.fetch.fetcher import fetching_a_document, verify_body
from lawc.fetch.result import Integrity, Verification
from lawc.fetch.silence import NO_ANSWER
from lawc.runs.fetch_state import DbFetchState

log = logging.getLogger("lawc.runs")

COPIES = "copies"
"""The `run.stats` key of a run that only keeps copies, from its first moment on. Nothing judges,
publishes or reads such a run as one that publishes."""
ASK_AGAIN = "ask_again"
"""The key in `stats.copies` of a complete copy for `BaseCollector.ask_again`."""
READ_COPIES = "read_copies"
"""The `run.stats` key of a run that read a copy later (`lawc.runs.read_copies`): an ordinary run
of the pipeline, which says what it read."""
WORKS = "works"
"""In `stats.read_copies`: the documents that were read, for a run that read a part of a copy."""

# Why a copy is not complete, in `stats.copies.why`. The daily email has its own words for these.
NOT_ENDED = "the run did not reach its end"
GAVE_WAY = "it gave up its place to the other runs before it was done"
OTHER_ROUTE = "only the primary route lists everything, and it took another route"
LATE_START = "its --since is later than the start that was due"

STANDS_STILL = timedelta(days=7)
"""A list that names no change for so long before the copy began is taken for one that stands still
(`BaseCollector.knows_until`). Not sooner: on a weekend or a holiday nothing may change."""

_ANSWERS = (
    DbFetchOutcome.OK,
    DbFetchOutcome.NOT_MODIFIED,
    DbFetchOutcome.NOT_FOUND,
    DbFetchOutcome.GONE,
    DbFetchOutcome.NO_CONTENT,
)
_NOT_ACCEPTABLE = 406
"""The portal has no file in the format asked for. The fetch layer counts it as an `error`; a bot
check with this status is `blocked`, and no answer."""


def is_answer(row: Any = FetchCopy) -> ColumnElement[bool]:
    """Whether the portal answered: with a file, or by saying that there is none. Any other
    outcome says nothing about the document, so the copy lacks it."""
    no_such_form = and_(
        row.outcome == DbFetchOutcome.ERROR, func.coalesce(row.status, 0) == _NOT_ACCEPTABLE
    )
    return or_(row.outcome.in_(_ANSWERS), no_such_form)


_BEST_FIRST = (case((is_answer(), 0), else_=1), FetchCopy.run_id.desc())
"""For the rows of several runs for one request."""


def copy_key(url: str, request_key: str, variant: str) -> str:
    """`fetch_copy.request_key`: what a request asked, the same for a run and for a reading.

    `request_key` and `variant` are those of `FetchResult`. A GET stands under its address in the
    form in which it is sent, as a reading sees no other. One that asks for another form of the
    document than usual has that behind it: an address can have a file for each language."""
    if request_key != url:  # a POST, which has no variant
        return request_key
    address = str(httpx2.URL(url))
    return f"GET {address} {variant}" if variant else address


def hash_of(request_key: str) -> ColumnElement[uuid.UUID]:
    """`fetch_copy.request_hash` of a request, as Postgres computes it."""
    return cast(func.md5(request_key), Uuid)


# --- what one run keeps ------------------------------------------------------------------ #


class GaveWayError(FetchStoppedError):
    """The run had its turn (`Copying`), and ends so that the worker can make other runs. No fault:
    the next turn goes on from it."""


class Copying(DbFetchState):
    """One run that keeps copies: its fetch state, a row for each request, and its end.

    `goes_on_from` names the runs whose answers it takes over, the newest first. `began` is when
    the first of those started. Only for a `first_copy`, which can take days, does an answer of
    another day than that of this run's start count.

    `turn` is how long the run may ask for documents before it gives way (`GaveWayError`), by
    `clock`. None: until it is done. `turns` names the runs just before this one that gave way:
    nothing that they asked is asked again, not even what failed or what the collector cannot use.
    Such documents at the start of the list would else fill every turn, and the others would never
    be reached.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        source_id: int,
        blobstore: BlobStore,
        *,
        source: RegisteredSource,
        primary: bool,
        first_copy: bool = False,
        goes_on_from: Sequence[int] = (),
        began: datetime | None = None,
        turn: timedelta | None = None,
        turns: Sequence[int] = (),
        clock: Clock | None = None,
    ) -> None:
        super().__init__(session_factory, source_id)
        self._store = blobstore
        self._source = source
        self._primary = primary
        self._first_copy = first_copy
        self._day: date | None = None
        self.goes_on_from = tuple(goes_on_from)
        self.began = began
        self.run_id = 0
        self._listed: set[tuple[object, str | None]] = set()
        self.taken_over: set[str] = set()
        self.stats: dict[str, Any] = {}
        self._turn = turn
        self._turns = tuple(turns)
        self._clock = clock or SystemClock()
        self._turn_began = 0.0
        self._sent = 0
        self._failed_before: set[str] = set()
        self._got_one = False
        self._gave_way = False

    async def starts(self, session: AsyncSession, run: Run) -> None:
        """Say on the run's row what it is, in the transaction that writes the row: a run that is
        killed never writes its end."""
        await session.refresh(run, ["started_at"])
        self.run_id, self.began = run.id, self.began or run.started_at
        self._day = day_in(self._source, run.started_at)
        self.stats = {"goes_on_from": list(self.goes_on_from), "began": self.began.isoformat()}
        if self._source.config.document_types:  # the requests can hold them, in this order
            self.stats["document_types"] = list(self._source.config.document_types)
        if files_of := self._source.config.files_of:
            self.stats["files_of"] = list(files_of)
        run.stats = {**run.stats, COPIES: self.stats}

    async def _write(self, session: AsyncSession, result: FetchResult) -> None:
        self._sent += 1
        # The fetch state is kept per address. The validators of a variant would make the portal
        # say "not changed" of it when the next request asks for the usual form.
        known = replace(result, etag=None, last_modified=None) if result.variant else result
        await super()._write(session, known)
        file = result.blob.sha256 if result.ok and result.blob is not None else None
        redirected = result.final_url != str(httpx2.URL(result.url))
        new = pg_insert(FetchCopy).values(
            run_id=self.run_id,
            source_id=self._source_id,
            fetched_at=result.fetched_at,
            status=self._status(result),
            outcome=DbFetchOutcome(result.outcome.value),
            request_key=copy_key(result.url, result.request_key, result.variant),
            raw_sha256=file,
            media_type=result.content_type if file is not None else None,
            final_url=result.final_url if redirected else None,
        )
        await session.execute(
            new.on_conflict_do_update(
                index_elements=[FetchCopy.run_id, FetchCopy.request_hash],
                set_={
                    name: new.excluded[name]
                    for name in (
                        "fetched_at",
                        "status",
                        "outcome",
                        "raw_sha256",
                        "media_type",
                        "final_url",
                    )
                },
                # The later answer counts, and a failed try never replaces an answer.
                where=or_(is_answer(new.excluded), ~is_answer()),
            ).inline()
        )

    def is_new(self, ref: DocRef) -> bool:
        """Whether this is the first time that the run is to fetch the document in this format. A
        run that publishes takes one format. A copy without the others would seem complete."""
        listed = (ref.dedup_key, ref.accept)
        new = listed not in self._listed
        self._listed.add(listed)
        return new

    async def fetch(self, collector: BaseCollector, ref: DocRef) -> RawFile:
        """The collector's own `fetch`, which gets the answers that an earlier run has. Lists are
        asked again, as they are requested outside of this."""
        self._check_turn()
        sent = self._sent
        collector.http.kept = self._kept if self.goes_on_from else None
        try:
            with fetching_a_document():
                return await collector.fetch(ref)
        finally:
            collector.http.kept = None
            self._got_one = self._got_one or self._sent > sent

    def _check_turn(self) -> None:
        """Raise GaveWayError when the turn is over. It is counted from the first document on that
        the portal is asked for, so that every turn gets one, however long the lists took."""
        now = self._clock.monotonic()
        if not self._got_one:
            self._turn_began = now
        elif self._turn is not None and now - self._turn_began >= self._turn.total_seconds():
            self._gave_way = True
            raise GaveWayError("", GAVE_WAY)

    async def _kept(
        self,
        url: str,
        request_key: str,
        variant: str,
        expected: ExpectedDigests | None,
        usable: Usable | None,
    ) -> Fetched | None:
        """An earlier run's answer, or None when the portal has to be asked: there is none, it is
        of another day, its file is missing, damaged or not the one that the source declares
        now, or the collector cannot use it. What an earlier turn of today got counts for this one
        as it is, a failed try too: then the copy ends as not complete, and its next try asks it."""
        key = copy_key(url, request_key, variant)
        async with self._sessions() as session:
            # The turns first: an answer counts before a later failure, so one of before them that
            # the collector cannot use would hide that a turn has asked again in vain.
            found = await answer_to(session, self._turns, key)
            if found is None:
                found = await answer_to(session, self.goes_on_from, key)
        if found is None:
            return None
        today = day_in(self._source, found.row.fetched_at) == self._day
        in_a_turn = today and found.row.run_id in self._turns
        if not found.is_answer:
            if not in_a_turn:
                return None
            self._failed_before.add(key)
            tried = await found.fetched(self._store, url, request_key, None)
            return replace(tried, failed_before=True)
        if not self._first_copy and not today:
            return None
        try:
            had = await found.fetched(self._store, url, request_key, expected)
        except (BlobStoreError, HashMismatchError) as error:
            log.warning("an answer of run %d is asked for again: %s", found.row.run_id, error)
            return None
        if had.result.integrity is Integrity.UNVERIFIED:  # the source has another file by now
            return None
        if usable is not None and not in_a_turn and not usable(had):
            log.info("an answer of run %d is no good and is asked for again", found.row.run_id)
            return None
        self.taken_over.add(key)
        return had

    async def last_answers(self) -> dict[str, datetime]:
        """`last_answers` before this copy."""
        return await last_answers(self._sessions, self._source, (self.run_id, *self.goes_on_from))

    async def to_ask_again(self) -> dict[str, str]:
        """`to_ask_again` before this copy."""
        return await to_ask_again(self._sessions, self._source, (self.run_id, *self.goes_on_from))

    def progress(self) -> dict[str, int]:
        """What the run's progress line adds."""
        return {"taken over": len(self.taken_over)}

    async def ended(
        self,
        *,
        succeeded: bool,
        failures: Mapping[str, int],
        without_file: int,
        gaps: Sequence[str],
        late: bool,
        knows_until: datetime | None = None,
        ask_again: Mapping[str, str] = MappingProxyType({}),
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
        failed += len(self._failed_before)  # in an earlier turn, so this run has no row of it
        why = []
        if not succeeded:
            why.append(GAVE_WAY if self._gave_way else NOT_ENDED)
        if failed:
            why.append(f"{failed} request{'' if failed == 1 else 's'} got no answer")
        if count := sum(failures.values()):
            stages = ", ".join(f"{stage} {n}" for stage, n in sorted(failures.items()))
            why.append(f"{count} document{'' if count == 1 else 's'} failed ({stages})")
        why.extend(gaps)
        if knows_until is not None:
            self.stats["knows_until"] = knows_until.isoformat()
            if self.began is not None and self.began - knows_until > STANDS_STILL:
                day = day_in(self._source, knows_until)
                why.append(f"its list knows of no change after {day}, so it may stand still")
        if not self._primary:
            why.append(OTHER_ROUTE)
        if late:
            why.append(LATE_START)
        if ask_again and not why:  # of a copy that is not complete it can be every document
            self.stats[ASK_AGAIN] = dict(ask_again)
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
    gave_way: bool
    """Whether the run ended because its turn was over (`GaveWayError`)."""
    silent: bool
    """Whether the run ended because its portal gave no answer (`lawc.fetch.silence`)."""
    document_types: tuple[str, ...]
    """The types that it asked for, in the order of its requests. Empty when it chose by none."""
    files_of: tuple[str, ...]
    """The source's `files_of` when the run was made: a reading asks for the same files."""

    @property
    def runs(self) -> tuple[int, ...]:
        """The runs whose rows make this copy, the newest first."""
        return (self.run_id, *self.goes_on_from)


def day_in(source: RegisteredSource, at: datetime) -> date:
    """The day of a moment in the source's own time zone, as its schedule names it."""
    return at.astimezone(ZoneInfo(source.config.schedule.timezone)).date()


def start_of(source: RegisteredSource, day: date) -> datetime:
    """When that day begins in the source's own time zone."""
    return datetime.combine(day, time.min, ZoneInfo(source.config.schedule.timezone))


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
            Run.stats["stopped"].astext.label("stopped"),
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
            gave_way=GAVE_WAY in (row.copies.get("why") or ()),
            silent=row.stopped == NO_ANSWER,
            document_types=tuple(row.copies.get("document_types") or ()),
            files_of=tuple(row.copies.get("files_of") or ()),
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
        self, store: BlobStore, url: str, request_key: str, expected: ExpectedDigests | None
    ) -> Fetched:
        """The answer as it came, at the time it came, with its file from the store. Raises what
        the store raises for a file that is missing or damaged, and HashMismatchError."""
        row, body, blob = self.row, None, None
        final_url = row.final_url or str(httpx2.URL(url))
        checked = Verification(Integrity.NONE)
        if row.raw_sha256 is not None:
            body = await store.get(row.raw_sha256)
            checked = verify_body(final_url, body, expected)
            key = self.blob_key or store.key_for(row.raw_sha256)
            blob = StoredBlob(row.raw_sha256, key, len(body), created=False)
        said = f"HTTP {row.status}" if row.status is not None else "no answer came"
        return Fetched(
            FetchResult(
                url=url,
                final_url=final_url,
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
                request_key=request_key,
            ),
            body,
        )


async def answer_to(session: AsyncSession, runs: Sequence[int], key: str) -> StoredAnswer | None:
    """What the runs of a copy (`Copy.runs`) got for one request (`copy_key`): an answer before a
    failed try, then the newest. None when none of them asked it."""
    found = (
        await session.execute(
            select(
                FetchCopy,
                is_answer(),
                func.coalesce(FetchCopy.media_type, RawSnapshot.media_type),
                RawSnapshot.blob_key,
            )
            .outerjoin(RawSnapshot, RawSnapshot.sha256 == FetchCopy.raw_sha256)
            .where(FetchCopy.run_id.in_(runs), FetchCopy.request_hash == hash_of(key))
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


async def last_answers(
    sessions: async_sessionmaker[AsyncSession], source: RegisteredSource, runs: Sequence[int]
) -> dict[str, datetime]:
    """When each address last gave a file, in the complete copies before the one that `runs` make
    (`Copy.runs`). So it says the same when that copy is read later. An answer of a copy that is
    not complete does not count: it can be the one that was no good."""
    async with sessions() as session:
        whole = {
            run
            for copy in await copies_of(session, source)
            if copy.complete and copy.run_id < min(runs)
            for run in copy.runs
        }
        found = await session.execute(
            select(FetchCopy.request_key, func.max(FetchCopy.fetched_at))
            .where(FetchCopy.run_id.in_(whole), FetchCopy.raw_sha256.is_not(None))
            .group_by(FetchCopy.request_key)
        )
        return {key: at for key, at in found}


async def to_ask_again(
    sessions: async_sessionmaker[AsyncSession], source: RegisteredSource, runs: Sequence[int]
) -> dict[str, str]:
    """What the last complete copy before the one that `runs` make (`Copy.runs`) had no good answer
    for (`BaseCollector.ask_again`). So it says the same when that copy is read later."""
    async with sessions() as session:
        before = [
            copy.run_id
            for copy in await copies_of(session, source)
            if copy.complete and copy.run_id < min(runs)
        ]
        if not before:
            return {}
        kept = Run.stats[COPIES][ASK_AGAIN]
        return await session.scalar(select(kept).where(Run.id == before[-1])) or {}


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
    "LATE_START",
    "NOT_ENDED",
    "OTHER_ROUTE",
    "READ_COPIES",
    "STANDS_STILL",
    "WORKS",
    "Copy",
    "Copying",
    "StoredAnswer",
    "answer_to",
    "answers_of",
    "copies_of",
    "copy_key",
    "day_in",
    "hash_of",
    "is_answer",
    "kept_copies",
    "last_answers",
    "start_after_copies",
    "to_ask_again",
    "what_to_do",
]

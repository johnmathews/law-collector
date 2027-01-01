"""`lawc read-copies`: read a day's copies with the source's reader, as a new run (W4).

A source with `collect_only = true` keeps each day's answers before it has a reader
(`lawc.runs.collect_only`). `read_copy` takes one copy and runs the source over it as a backfill
through the pipeline: staged, judged and published as any run. The network is `CopiedAnswers`, so
no request is sent, and each document was seen when its answer came.

Copies are read oldest first: a text of day 1 that is published after that of day 2 would stand in
the history as the newer one. docs/collectors.md §6.7.
"""

import json
import logging
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field, fields, replace
from datetime import UTC, date, datetime
from typing import Any

import httpx2
from prometheus_client import CollectorRegistry
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.blobstore import BlobStore, BlobStoreError
from lawc.collectors.base import (
    BaseCollector,
    CollectorError,
    CollectorWithoutReader,
    DocRef,
    KnownVersion,
    NoFetchState,
    NormalizedDocument,
    RawSnapshot,
    Route,
    SourceHttp,
)
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import FetchOutcome, Run, RunKind, RunStatus, RunVerdict, Source
from lawc.fetch import request_key
from lawc.fetch.metrics import FetchMetrics
from lawc.pipeline.service import PipelineOutcome, run_pipeline
from lawc.pipeline.verdicts import VerdictProvider
from lawc.runs.close import CLOSED
from lawc.runs.copies import READ_COPIES, Copy, answer_to, copies_of
from lawc.runs.reparse import NotStoredError, ReadOnlyBlobStore, VirtualClock
from lawc.runs.service import RunEnvironment

log = logging.getLogger("lawc.runs.read_copies")

MAX_NAMED_DAYS = 10
"""Days that a refusal names."""


class ReadRefusedError(ValueError):
    """The copy cannot be read; the message says why. Nothing was written."""


@dataclass(frozen=True, slots=True)
class CopyRead:
    """One copy that was read: the run that read it, and how many copies wait after it."""

    copy: Copy
    outcome: PipelineOutcome
    left: int

    def summary(self) -> dict[str, Any]:
        """As JSON-ready values (the CLI prints them)."""
        return {
            **self.outcome.summary(),
            READ_COPIES: {"run": self.copy.run_id, "day": self.copy.day.isoformat()},
            "left": self.left,
        }


# --- which copy ---------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class _Readings:
    """What was read or published of the source already."""

    read: frozenset[int]
    """The runs whose copy was read and published."""
    published_at: datetime | None
    """When the last published run started that asked the portal itself."""
    waits: str | None
    """Why an earlier reading comes first, or None."""

    def is_late(self, copy: Copy) -> bool:
        """Whether something newer is published than what the copy holds."""
        return copy.run_id < max(self.read, default=0) or (
            self.published_at is not None and copy.started_at < self.published_at
        )


async def _readings(session: AsyncSession, source: RegisteredSource) -> _Readings:
    of_source = (Run.source_id == Source.id, Source.key == source.key)
    published_at = await session.scalar(
        select(func.max(Run.started_at)).where(
            *of_source, Run.verdict == RunVerdict.PUBLISHABLE, Run.kind != RunKind.BACKFILL
        )
    )
    found = await session.execute(
        select(
            Run.id,
            Run.status,
            Run.verdict,
            Run.stats.has_key(CLOSED).label("closed"),
            Run.stats[READ_COPIES]["run"].as_integer().label("of_run"),
            Run.stats[READ_COPIES]["day"].astext.label("day"),
        )
        .where(*of_source, Run.stats.has_key(READ_COPIES))
        .order_by(Run.id)
    )
    read, waits = set(), None
    for row in found:
        named = f"run {row.id}, which read the copy of {row.day},"
        if row.verdict is RunVerdict.PUBLISHABLE:
            read.add(row.of_run)
        elif row.verdict is RunVerdict.HELD and not row.closed:
            waits = (
                f"{named} is held. Publish it with `lawc release {row.id}`, or give it up with "
                f"`lawc runs close {row.id} --reason TEXT`"
            )
        elif row.verdict is None and row.status is RunStatus.SUCCEEDED:
            waits = (
                f"{named} waits for its verdict. Publish it with `lawc publish {row.id}`, or give "
                f"it up with `lawc runs cancel {row.id}`"
            )
    return _Readings(frozenset(read), published_at, waits)


def _readable(copies: Sequence[Copy]) -> list[Copy]:
    """The copies of runs that reached their end, without those that a later one contains."""
    ended = [copy for copy in copies if copy.status is RunStatus.SUCCEEDED]
    contained = {run_id for copy in ended for run_id in copy.goes_on_from}
    return [copy for copy in ended if copy.run_id not in contained]


def _days(copies: Sequence[Copy]) -> str:
    days = list(dict.fromkeys(copy.day.isoformat() for copy in copies))
    shown = days[:MAX_NAMED_DAYS]
    more = f" and {len(days) - len(shown)} more" if len(days) > len(shown) else ""
    return ", ".join(shown) + more


async def _choose(
    session: AsyncSession, source: RegisteredSource, day: date | None, *, skip_earlier: bool
) -> tuple[Copy, int]:
    """The copy to read now and the number of copies after it, or ReadRefusedError."""
    key = source.key
    copies = _readable(await copies_of(session, source))
    if not copies:
        msg = (
            f"{key} has no copy to read: no run of it has kept daily copies to its end "
            "(collect_only = true in its source.toml)"
        )
        raise ReadRefusedError(msg)
    had = await _readings(session, source)
    if had.waits is not None:
        msg = f"the next copy of {key} cannot be read yet: {had.waits}"
        raise ReadRefusedError(msg)
    waiting = [c for c in copies if c.run_id not in had.read and not had.is_late(c)]
    if day is None:
        if not waiting:
            late = [c for c in copies if c.run_id not in had.read]
            msg = f"every copy of {key} is read" + (
                f", but for those of {_days(late)}: their texts would come after newer ones"
                if late
                else ""
            )
            raise ReadRefusedError(msg)
        return waiting[0], len(waiting) - 1
    of_day = [c for c in copies if c.day == day]
    if not of_day:
        msg = f"{key} has no copy of {day}. It has copies of {_days(copies)}"
        raise ReadRefusedError(msg)
    chosen = next((c for c in waiting if c.day == day), None)
    if chosen is None:
        if all(c.run_id in had.read for c in of_day):
            msg = f"the copy of {key} of {day} is read already"
        else:
            msg = (
                f"the copy of {key} of {day} cannot be read: a later day is read or published "
                "already, so its texts would come after newer ones in the history"
            )
        raise ReadRefusedError(msg)
    earlier = [c for c in waiting if c.run_id < chosen.run_id]
    if earlier and not skip_earlier:
        msg = (
            f"the copy of {key} of {day} comes after copies that are not read yet: "
            f"{_days(earlier)}. Read those first (`lawc read-copies {key}` takes the oldest), or "
            "leave them out for ever with --skip-earlier"
        )
        raise ReadRefusedError(msg)
    return chosen, sum(c.run_id > chosen.run_id for c in waiting)


# --- the copy as the network ----------------------------------------------------------------- #


class CopiedAnswers(httpx2.AsyncBaseTransport):
    """An HTTP transport that answers each request as the portal did in one copy.

    Nothing is ever sent. A request that the copy does not have, or whose file the store has no
    more, raises NotStoredError: the document fails with that reason, and a list ends the run. A
    request that got no answer on that day gets none now.
    """

    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], blobstore: BlobStore, copy: Copy
    ) -> None:
        self._sessions = sessions
        self._store = blobstore
        self._copy = copy
        self.newest = copy.began
        """When the latest answer came that was given so far: a withdrawal was seen then."""
        self.of_document: datetime | None = None
        """The same, of the document that is fetched now."""

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        address = str(request.url)
        try:
            sent = json.loads(request.content) if request.content else None
        except ValueError:
            sent = None
        key = request_key(address, sent)
        if request.method != ("GET" if sent is None else "POST"):
            msg = f"a reading of copies sends no requests: refusing {request.method} {address}"
            raise NotStoredError(msg)
        async with self._sessions() as session:
            found = await answer_to(session, self._copy.runs, key)
        if found is None:
            msg = (
                f"the copy of {self._copy.day} (run {self._copy.run_id}) has no answer to {key}: "
                "the run never asked it"
            )
            raise NotStoredError(msg)
        row = found.row
        self.newest = max(self.newest, row.fetched_at)
        self.of_document = max(self.of_document or row.fetched_at, row.fetched_at)
        if not found.is_answer:
            status = f"HTTP {row.status}" if row.status is not None else "no connection"
            msg = f"run {row.run_id} got no answer to this request ({status})"
            raise httpx2.ConnectError(msg, request=request)
        if row.raw_sha256 is None:
            return httpx2.Response(row.status or 404, request=request)
        try:
            body = await self._store.get(row.raw_sha256)
        except BlobStoreError as error:
            msg = f"the file that run {row.run_id} got for {key} cannot be read ({error})"
            if row.raw_sha256 not in msg:
                msg += f"; its sha256 is {row.raw_sha256}"
            raise NotStoredError(msg) from error
        # "Not changed" was said of a file that we had: now it is the whole answer.
        status_code = row.status if row.outcome is FetchOutcome.OK and row.status else 200
        headers = {"Content-Type": found.media_type} if found.media_type else {}
        return httpx2.Response(status_code, content=body, headers=headers, request=request)


@dataclass
class _Plan:
    """What the wrapped source needs of the copy that it reads."""

    env: RunEnvironment
    source: RegisteredSource
    copy: Copy
    answers: CopiedAnswers
    day: date | None
    skip_earlier: bool

    async def check_again(self) -> None:
        """Under the source's run lock: nothing was read or published since the copy was chosen."""
        async with self.env.session_factory() as session:
            try:
                chosen, _ = await _choose(
                    session, self.source, self.day, skip_earlier=self.skip_earlier
                )
            except ReadRefusedError as error:
                raise CollectorError(str(error)) from error
        if chosen.run_id != self.copy.run_id:
            msg = (
                f"another reading of {self.source.key} ended meanwhile, so the copy to read is now "
                f"that of run {chosen.run_id}, not of run {self.copy.run_id}"
            )
            raise CollectorError(msg)


class CopyReadingCollector(BaseCollector):
    """The source's collector over one copy: the discovery of that day, as a backfill of it."""

    def __init__(self, inner: BaseCollector, plan: _Plan) -> None:
        super().__init__(inner.config, inner.http)
        self.inner = inner
        self.plan = plan

    def routes(self) -> Sequence[Route]:
        return [replace(route, backfill=True) for route in self.inner.routes()]

    def discover(self, since: datetime, *, route: str | None = None) -> AsyncIterator[DocRef]:
        msg = "a copy is read as a backfill"
        raise CollectorError(msg)

    async def backfill(
        self, start: date, end: date, *, route: str | None = None
    ) -> AsyncIterator[DocRef]:
        await self.plan.check_again()
        copy = self.plan.copy
        if copy.since is None:  # pragma: no cover - a run that keeps copies records it at once
            msg = f"run {copy.run_id} has no start of its discovery"
            raise CollectorError(msg)
        async for ref in self.inner.discover(copy.since, route=copy.route):
            yield ref

    def version_of(self, ref: DocRef) -> KnownVersion | None:
        return self.inner.version_of(ref)

    async def fetch(self, ref: DocRef) -> RawSnapshot:
        self.plan.answers.of_document = None
        raw = await self.inner.fetch(ref)
        seen = self.plan.answers.of_document
        return raw if seen is None else replace(raw, retrieved_at=seen)

    def parse(self, raw: RawSnapshot) -> NormalizedDocument:
        return self.inner.parse(raw)

    def declared_schema_version(self, raw: RawSnapshot) -> str | None:
        return self.inner.declared_schema_version(raw)


@dataclass(frozen=True, slots=True)
class _CopyReadingSource(RegisteredSource):
    plan: _Plan = field(compare=False)

    def create(self, http: SourceHttp | None = None) -> BaseCollector:
        return CopyReadingCollector(RegisteredSource.create(self, http), self.plan)


async def read_copy(
    env: RunEnvironment,
    source: RegisteredSource,
    *,
    day: date | None = None,
    skip_earlier: bool = False,
    verdicts: VerdictProvider | None = None,
) -> CopyRead:
    """Read the oldest copy of `source` that is not read yet, or that of `day`, and publish it.

    Works while `collect_only` is still set, and that is the order to use: read every copy, and
    only then let the source publish. Raises ReadRefusedError before anything is written, and what
    `run_pipeline` raises (SourceBusyError).
    """
    if issubclass(source.collector_class, CollectorWithoutReader):
        msg = (
            f"{source.key} has no reader yet, so its copies cannot be read. They stay stored "
            "until it has one"
        )
        raise ReadRefusedError(msg)
    async with env.session_factory() as session:
        copy, left = await _choose(session, source, day, skip_earlier=skip_earlier)
    answers = CopiedAnswers(env.session_factory, env.blobstore, copy)
    wrapped = _CopyReadingSource(
        **{
            **{item.name: getattr(source, item.name) for item in fields(source)},
            "config": source.config.model_copy(update={"collect_only": False}),
        },
        plan=_Plan(env, source, copy, answers, day, skip_earlier),
    )
    log.info(
        "reading the copy of %s that run %d of %s made",
        copy.day,
        copy.run_id,
        source.key,
        extra={"source": source.key, "copy_run": copy.run_id, "left": left},
    )
    outcome = await run_pipeline(
        replace(
            env,
            blobstore=ReadOnlyBlobStore(env.blobstore),
            transport=answers,
            clock=VirtualClock(),  # no source to pace for
            sends_nothing=True,
            fetch_state_store=NoFetchState(),
            fetch_metrics=FetchMetrics(CollectorRegistry()),  # never on /metrics
            reading=reading_of(copy),
            seen_at=lambda: answers.newest,
        ),
        wrapped,
        kind=RunKind.BACKFILL,
        window=(copy.day, copy.day),
        route=copy.route,
        verdicts=verdicts,
    )
    return CopyRead(copy, outcome, left)


def reading_of(copy: Copy) -> dict[str, Any]:
    """What the row of the run that reads `copy` says of it (`stats.read_copies`). The publish
    takes the day from it, and the next discovery its start (`lawc.runs.copies`)."""
    return {
        "run": copy.run_id,
        "day": copy.day.isoformat(),
        "began": copy.began.astimezone(UTC).isoformat(),
        "since": copy.since.isoformat() if copy.since is not None else None,
        "complete": copy.complete,
    }


__all__ = ["CopiedAnswers", "CopyRead", "ReadRefusedError", "read_copy", "reading_of"]

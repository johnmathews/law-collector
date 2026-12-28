"""`lawc compare` (W64): a source's own list of a route against what is published.

A backfill reads a list that keeps moving: works enter and leave it while a run of days goes
through it, and a document that failed is in the list and not in the database. `compare_route`
reads the list now and tells, per document (a work in one language):

- **missing**: listed, not published, and nothing says it cannot be collected. Its note names
  the last failed download, if a run recorded one.
- **refused**: listed, not published, and the last run that tried it could not take the file:
  the parser refused it, or it is over the download limit. Collecting it again gives the same
  answer until the code changes.
- **no document**: a listed work that gives none, with the collector's reason (for eu_cellar
  mostly `no_text_language`).
- **gone**: published, last collected through this route and no longer listed, with the
  reason found, or `unexplained`. Nothing is withdrawn: leaving a list says nothing about the law.
- **not listed**: published, last collected through another route, of the kind this one lists,
  and not in its list, with the reason in the same way. It may never have been in it. (A run
  puts its id on every document it sees, so a later route takes a document over.)
- **not read**: listed, but the requests ended before the work was described.

**It writes nothing of its own**: no document, run or staged row, and no raw file (the
answers are not kept, `_KeepNothing`). It holds the source's run lock while it asks, so the
source never gets a run's requests and these at once.

**A failed request ends the asking.** The fetch layer has then already tried as often as the
source's policy allows, or met a bot check, which nobody may retry. What was read is still
reported, the rest is `not read`, and the comparison is incomplete, as it is when the number
of works found does not lie between the counts before and after the list. After a list that
broke off nothing is called gone: the document may be on a page that was not read.
"""

import logging
import shlex
from collections import Counter, defaultdict
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from itertools import batched
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.blobstore import InMemoryBlobStore, StoredBlob
from lawc.blobstore.keys import sha256_hex
from lawc.collectors.base import CollectorError, ComparesWorks, ListedWork, SourceHttp
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Expression, Run, Source, Work
from lawc.db.repository import expression_is_visible
from lawc.fetch import Fetcher, FetchError
from lawc.runs.locking import source_lock
from lawc.runs.service import PARSE_STAGES, RunEnvironment, pace_for

log = logging.getLogger("lawc.runs.compare")

UNEXPLAINED = "unexplained"
NOT_ASKED = "reason not asked"
OTHER_LANGUAGE = "the EU does not offer this language"
_OVER_THE_LIMIT = "bytes limit"  # how the fetch layer words a body it does not take
_LOG_EVERY = 50  # batches


class NothingCollectedError(RuntimeError):
    """The database has no row for the source, so nothing of it is published."""


class State(StrEnum):
    MISSING = "missing"
    REFUSED = "refused"
    NO_DOCUMENT = "no document"
    GONE = "gone"
    NOT_LISTED = "not listed"
    NOT_READ = "not read"


@dataclass(frozen=True, slots=True, order=True)
class Item:
    """One line of the result. `language` is empty where the line is about a whole work."""

    state: State
    work: str
    language: str = ""
    name: str = ""
    note: str = ""


@dataclass(slots=True)
class Comparison:
    source: str
    route: str
    compared_at: datetime
    listed: int = 0
    counted: tuple[int | None, int | None] = (None, None)
    documents: int = 0
    """Documents of the described works."""
    published: int = 0
    """Published documents of the kind the route lists."""
    list_is_whole: bool = False
    items: list[Item] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    """Why the result is incomplete, empty when it is complete."""

    def of(self, state: State) -> list[Item]:
        return sorted(item for item in self.items if item.state is state)


@dataclass(frozen=True, slots=True)
class _Published:
    language: str
    name: str
    covered: bool
    """Of the kind the route lists."""
    absent: State
    """What it is when the list does not hold it."""


@dataclass(frozen=True, slots=True)
class _Failure:
    refused: bool
    note: str


class _KeepNothing(InMemoryBlobStore):
    """The fetch layer stores each answer it accepts. A comparison reads over a thousand of
    them and needs none again, so they are neither written nor held in memory."""

    async def put(self, data: bytes, *, content_type: str | None = None) -> StoredBlob:
        digest = sha256_hex(data)
        return StoredBlob(sha256=digest, key=self.key_for(digest), size=len(data), created=False)


async def compare_route(env: RunEnvironment, source: RegisteredSource, route: str) -> Comparison:
    """Compare one route's list with the published documents.

    Raises SourceBusyError while a run of the source holds its lock and NothingCollectedError
    for a source without a row, both before any request, and TypeError for a source whose
    collector is not a `ComparesWorks`.
    """
    async with env.session_factory() as session:
        source_id = await session.scalar(select(Source.id).where(Source.key == source.key))
    if source_id is None:
        msg = f"{source.key} has collected nothing in this database, so there is nothing to compare"
        raise NothingCollectedError(msg)
    result = Comparison(source.key, route, datetime.now(UTC))
    async with source_lock(env.engine, source_id, source.key):
        store = _KeepNothing()
        async with Fetcher(
            source.config.host_policies(),
            store,
            transport=env.transport,
            clock=env.clock,
            pace=pace_for(env, who=f"lawc compare {source.key}"),
        ) as fetcher:
            collector = source.create(SourceHttp(fetcher, store))
            if not isinstance(collector, ComparesWorks):
                msg = f"{source.key} cannot be compared"
                raise TypeError(msg)
            async with env.session_factory() as session:
                # Postgres itself refuses a write from here.
                await session.execute(text("SET TRANSACTION READ ONLY"))
                published = await _published(session, source_id, collector, route)
                failures = await _failures(session, source_id)
            result.published = sum(document.covered for document in published.values())
            await _Comparing(collector, route, published, failures, result).run()
    return result


async def _published(
    session: AsyncSession, source_id: int, collector: ComparesWorks, route: str
) -> dict[str, _Published]:
    """Every published document of the source, by its id in the source."""
    rows = await session.stream(
        select(
            Expression.native_id,
            Expression.language,
            Expression.source_metadata["celex"].astext,
            Work.type,
            Work.source_metadata["celex"].astext,
            Work.source_metadata["sector"].astext,
            Run.stats["route"].astext,
        )
        .join(Work, Work.id == Expression.work_id)
        .outerjoin(Run, Run.id == Expression.run_id)
        .where(
            Work.source_id == source_id,
            Expression.native_id.is_not(None),
            expression_is_visible(Expression.id, Work.id),
        )
    )
    return {
        native_id: _Published(
            language=language,
            name=version or celex or "",
            covered=collector.covers(route, work_type, {"celex": celex, "sector": sector}),
            absent=State.GONE if through == route else State.NOT_LISTED,
        )
        async for native_id, language, version, work_type, celex, sector, through in rows
    }


async def _failures(session: AsyncSession, source_id: int) -> dict[str, _Failure]:
    """The last recorded failure of each document. A run names its first 50 failures and
    up to 10,000 parse failures (`lawc.runs.service`), so a failed download may be unnamed."""
    runs = await session.execute(
        select(Run.id, Run.stats["failed_snapshots"], Run.stats["failed_documents"])
        .where(Run.source_id == source_id)
        .order_by(Run.id)
    )
    failures: dict[str, _Failure] = {}
    for run_id, snapshots, documents in runs:
        for document, _ in snapshots or ():
            failures[document] = _Failure(True, f"run {run_id}, parse")
        for entry in documents or ():
            failures[entry["expression_native_id"]] = _failure(run_id, entry)
    return failures


def _failure(run_id: int, entry: Mapping[str, Any]) -> _Failure:
    stage, reason = str(entry["stage"]), " ".join(str(entry["reason"]).split())
    return _Failure(
        refused=stage in PARSE_STAGES or _OVER_THE_LIMIT in reason,
        note=f"run {run_id}, {stage}: {reason}",
    )


class _AskingEndedError(Exception):
    """A request failed: ask the source nothing more."""


@dataclass(slots=True)
class _Comparing:
    collector: ComparesWorks
    route: str
    published: Mapping[str, _Published]
    failures: Mapping[str, _Failure]
    result: Comparison
    works: dict[str, ListedWork | None] = field(default_factory=dict)
    """Every listed work, with its description once it is read."""

    async def run(self) -> None:
        try:
            await self._list()
            await self._describe()
        except _AskingEndedError:
            pass
        self._new()
        await self._gone()

    def _ended(self, what: str, error: Exception) -> _AskingEndedError:
        self.result.problems.append(f"{what} failed, and nothing was asked after it: {error}")
        return _AskingEndedError(what)

    async def _list(self) -> None:
        before = await self._count("the count before the list")
        self.result.counted = (before, None)
        try:
            async for page in self.collector.listed_pages(self.route):
                self.works.update(dict.fromkeys(page))
                self.result.listed = len(self.works)
        except (CollectorError, FetchError) as error:
            raise self._ended(f"the list, after {len(self.works)} works,", error) from error
        self.result.list_is_whole = True
        after = await self._count("the count after the list")
        self.result.counted = (before, after)
        if not min(before, after) <= len(self.works) <= max(before, after):
            self.result.problems.append(
                f"the counts do not agree: the list gave {len(self.works)} works, and the "
                f"source counted {before} before and {after} after it"
            )

    async def _count(self, what: str) -> int:
        today = self.result.compared_at.date()
        try:
            return await self.collector.count_works([self.route], today, today)
        except (CollectorError, FetchError) as error:
            raise self._ended(what, error) from error

    async def _describe(self) -> None:
        for number, batch in enumerate(self._batches(sorted(self.works)), start=1):
            try:
                described = await self.collector.describe_works(batch)
            except (CollectorError, FetchError) as error:
                raise self._ended("reading what the works hold", error) from error
            self.works.update({work.work: work for work in described})
            if number % _LOG_EVERY == 0:
                log.info("compared %d of %d listed works", number * len(batch), len(self.works))

    def _batches(self, works: Sequence[str]) -> Iterator[list[str]]:
        return (
            list(batch) for batch in batched(works, self.collector.describe_batch(), strict=False)
        )

    def _new(self) -> None:
        """What is in the list and not published."""
        items = self.result.items
        for work, listed in self.works.items():
            if listed is None:
                items.append(Item(State.NOT_READ, work))
                continue
            self.result.documents += len(listed.documents)
            if not listed.documents:
                reason = listed.left_out or "no reason given"
                items.append(Item(State.NO_DOCUMENT, work, "", listed.name, reason))
            for language, document in listed.documents.items():
                if document in self.published:
                    continue
                failure = self.failures.get(document, _Failure(False, ""))
                state = State.REFUSED if failure.refused else State.MISSING
                items.append(Item(state, work, language, listed.name, failure.note))

    async def _gone(self) -> None:
        """What is published and not in the list, which has to be whole to say so."""
        if not self.result.list_is_whole:
            return
        named: defaultdict[str, list[str]] = defaultdict(list)
        listed_documents: set[str] = set()
        for listed in self.works.values():
            if listed is not None:
                named[listed.name].append(listed.work)
                listed_documents.update(listed.documents.values())
        named.pop("", None)  # a work without a name is no version of another
        absent: dict[str, list[_Published]] = {}
        for document, stored in self.published.items():
            if not stored.covered or document in listed_documents:
                continue
            work = self.collector.work_of(document)
            if work not in self.works:
                absent.setdefault(work, []).append(stored)
            elif (listed := self.works[work]) is not None:
                self._add_absent(work, stored, _lost_language(listed))
        ask = [work for work, documents in absent.items() if not named.get(documents[0].name)]
        reasons = await self._reasons(sorted(ask))
        for work, documents in absent.items():
            for stored in documents:
                if others := named.get(stored.name):
                    reason = f"the list has the same version under another id: {', '.join(others)}"
                else:
                    reason = reasons[work]
                self._add_absent(work, stored, reason)

    def _add_absent(self, work: str, stored: _Published, reason: str) -> None:
        self.result.items.append(Item(stored.absent, work, stored.language, stored.name, reason))

    async def _reasons(self, works: Sequence[str]) -> dict[str, str]:
        """A reason for each work; `NOT_ASKED` once a request has failed."""
        reasons = dict.fromkeys(works, NOT_ASKED)
        if any(work is None for work in self.works.values()):
            return reasons  # the asking ended before
        for batch in self._batches(works):
            try:
                found = await self.collector.why_gone(self.route, batch)
            except (CollectorError, FetchError) as error:
                self._ended("asking why documents are gone", error)
                break
            reasons.update({work: found.get(work, UNEXPLAINED) for work in batch})
        return reasons


def _lost_language(listed: ListedWork) -> str:
    if listed.documents:
        return OTHER_LANGUAGE
    return f"its work is listed and gives no document ({listed.left_out})"


def _explained(items: Sequence[Item]) -> str:
    unexplained = sum(item.note == UNEXPLAINED for item in items)
    return f"{len(items)} ({unexplained} unexplained)"


def _one_line(text: str) -> str:
    """The source's names and errors without line breaks and escape codes: a line that they
    made could pass for a command."""
    return "".join(char if char.isprintable() else " " for char in text)


def report(result: Comparison, named_works: tuple[str, int]) -> Iterator[str]:
    """The comparison as `lawc compare` prints it: a summary, one tab-separated line an item
    (state, work, language, name, note), then the commands that collect what is missing.
    `named_works` is the route and the longest list `lawc backfill --works` takes."""
    head = f"{result.source}, route {result.route}, {result.compared_at:%Y-%m-%d %H:%M} UTC"
    yield head if not result.problems else f"{head}: INCOMPLETE"
    for problem in result.problems:
        yield f"incomplete because {_one_line(problem)}"
    before, after = ("?" if count is None else count for count in result.counted)
    yield f"listed works: {result.listed} (counted {before} before and {after} after the list)"
    yield f"documents of the works read: {result.documents}"
    yield f"published documents of this kind: {result.published}"
    missing = result.of(State.MISSING)
    yield f"missing: {len(missing)}, in {len({item.work for item in missing})} works"
    yield f"refused before: {len(result.of(State.REFUSED))}"
    reasons = Counter(item.note for item in result.of(State.NO_DOCUMENT))
    by_reason = ", ".join(f"{_one_line(why)} {count}" for why, count in reasons.most_common())
    yield f"works that give no document: {reasons.total()}" + (by_reason and f" ({by_reason})")
    if result.list_is_whole:
        yield f"gone from the list: {_explained(result.of(State.GONE))}; nothing is withdrawn"
        others = _explained(result.of(State.NOT_LISTED))
        yield f"last collected through another route and not in the list: {others}"
    else:
        yield "gone from the list: not compared, because the list is not whole"
    yield f"works not read: {len(result.of(State.NOT_READ))}"
    for state in State:
        for item in result.of(state):
            said = (item.state, item.work, item.language, item.name, item.note)
            yield "\t".join(map(_one_line, said))
    route, longest = named_works
    for works in batched(sorted({item.work for item in missing}), longest, strict=False):
        yield shlex.join(("lawc", "backfill", result.source, "--route", route, "--works", *works))

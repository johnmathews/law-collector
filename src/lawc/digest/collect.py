"""What the daily email needs from the database, as of one moment (docs/daily-email.md section 4).

Everything is read in one transaction, so all of it is about one state of the tables. When a
query fails the whole reading fails, and the email is tried again: half a reading would say that
nothing happened. The missing documents may fail alone, and then the email says so. So may the
figures of the compared texts: then their alerts decide.
"""

import logging
import re
import shlex
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from itertools import batched, pairwise
from typing import Any
from zoneinfo import ZoneInfo

from croniter import croniter
from sqlalchemy import Row, ScalarSelect, and_, case, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.collectors.base import ComparesWorks
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import (
    ChangeEvent,
    Expression,
    Run,
    RunKind,
    RunStatus,
    RunVerdict,
    Source,
    Work,
)
from lawc.db.models.fetch import FetchHost
from lawc.db.models.first_batch import FirstBatchRelease
from lawc.db.models.healer import Incident, IncidentState
from lawc.db.models.missing import MissingVersion
from lawc.db.models.repair_note import RepairNote
from lawc.db.repository import expression_is_visible
from lawc.digest.facts import (
    AMSTERDAM,
    SOME,
    AlertFact,
    Alerts,
    ClosedPortal,
    CopyFact,
    Facts,
    GoingOn,
    IncidentFact,
    MissedRun,
    MissingDocument,
    NoteFact,
    RunFact,
    SourceInfo,
    Why,
)
from lawc.digest.grafana import LIVE
from lawc.digest.names import has_id, label, law_of, named
from lawc.health.known_again import START_MOVED, UNPUBLISHED
from lawc.pipeline.verdicts import CORRECTS
from lawc.runs.close import CLOSED
from lawc.runs.copies import COPIES, GAVE_WAY, READ_COPIES, WORKS, day_in
from lawc.runs.failures import REFUSALS, TOO_LARGE, WEB_PAGE, too_large, tried_before
from lawc.runs.jobs import run_lock_held, sources_in_the_queue
from lawc.runs.look_back import REMEMBER_LONGER
from lawc.runs.reparse import REPARSE_OF
from lawc.runs.service import NO_ANSWER, SHORT, STARTS_LATE, on_primary_route

# The dashboard's own rules: how long a run may be publishing, and which held run a later run made
# needless. The email and the dashboard must not differ about them, so these are no copies.
from lawc.runs.source_metrics import PUBLISHING, _came_back, _Judged, open_text_figures

log = logging.getLogger("lawc.digest")

TEXT_ALERTS = {
    "law-collector: text differs from its file": "lawc_source_differing_texts",
    "law-collector: texts could not be compared": "lawc_source_uncompared_texts",
}
"""Alerts that fire while a figure is above 0. Each follows its figure some minutes late."""

LOOK_BACK = timedelta(days=90)
"""How far back a missed run is looked for. Runs and missing documents have no limit: one that
is still open stays in the email."""
GRACE = timedelta(minutes=30)
"""A daily run that was due less than this ago may still start."""
TIMEOUT_MS = 60_000
_BATCH = 1_000
SHOWN = 10
"""So many of a backfill's works are in the command that starts it again. Of more, none is: a
command that ends in "..." cannot be typed."""

NAMES = {
    "nl_bwb": "Dutch laws",
    "nl_op": "Dutch publications",
    "eu_cellar": "EU law",
    "uk_fca_handbook": "FCA Handbook",
    "uk_govuk": "GOV.UK",
}
"""The email's short names. A source without one has the name in its `source.toml`."""

_RELEASED = re.compile(r"released by hand.*?; it was held: ", re.DOTALL)
_UNREACHABLE = re.compile(r"FetchFailedError|the \w+ request failed")
DAILY = (RunKind.SCHEDULED, RunKind.MANUAL)


def source_infos(sources: Iterable[RegisteredSource]) -> tuple[SourceInfo, ...]:
    return tuple(
        SourceInfo(
            source.key,
            NAMES.get(source.key, source.config.about.name),
            tuple(host.lower() for host in source.config.hosts),
            source.config.enabled,
            source.config.collect_only,
        )
        for source in sources
    )


async def _run_rows(
    session: AsyncSession, keys: Collection[str], at: datetime
) -> Sequence[Row[*tuple[Any, ...]]]:
    found = await session.execute(
        select(
            Run.id,
            Source.key,
            Run.kind,
            Run.status,
            Run.verdict,
            Run.verdict_reason,
            Run.error,
            Run.started_at,
            Run.finished_at,
            Run.failed_count,
            Run.parsed_count,
            Run.discovered_count,
            Run.stats.has_key(CORRECTS).label("corrects"),
            Run.stats[REPARSE_OF].as_integer().label("rereads"),
            func.coalesce(Run.stats["reparse"].has_key("from_staged"), False).label("whole"),
            Run.stats["route"].astext.label("route"),
            Run.stats["since"].astext.label("since"),
            Run.stats["window"].label("window"),
            Run.stats["works"].label("works"),
            Run.stats["reuse"].label("reuse"),
            Run.stats.has_key(STARTS_LATE).label("late"),
            Run.stats[CLOSED].label("closed"),
            or_(Run.stats.has_key(SHORT), Run.stats.has_key(START_MOVED)).label("lacks"),
            run_lock_held(Run.source_id).label("locked"),
            Run.stats[COPIES].label("copies"),
            case((Run.stats.has_key(COPIES), Run.stats["failed_documents"])).label(
                "failed_in_copy"
            ),
            Run.stats[READ_COPIES]["run"].as_integer().label("reads"),
            Run.stats[READ_COPIES][WORKS].label("read_works"),
            Run.stats["stopped"].astext.label("stopped"),
            Run.stats["stopped_host"].astext.label("stopped_host"),
            Run.stats["stopped_requests"].as_integer().label("stopped_requests"),
        )
        .join(Source, Source.id == Run.source_id)
        .where(Source.key.in_(keys), Run.started_at <= at)
        .order_by(Run.id)
    )
    return found.all()


async def _releases(
    session: AsyncSession, rows: Iterable[Row[*tuple[Any, ...]]]
) -> dict[int, datetime]:
    """When each released run went live: its row keeps the end of the run, so this is the time that
    its changes carry (the start of the publish). A run that changed nothing is not in here."""
    ids = [row.id for row in rows if _RELEASED.match(row.verdict_reason or "")]
    if not ids:
        return {}
    found = await session.execute(
        select(ChangeEvent.run_id, func.max(ChangeEvent.recorded_at))
        .where(ChangeEvent.run_id.in_(ids))
        .group_by(ChangeEvent.run_id)
    )
    return {run_id: moment for run_id, moment in found if run_id is not None}


def _copy(row: Row[*tuple[Any, ...]], source: RegisteredSource) -> CopyFact | None:
    """What a run made that only keeps copies. One that was killed wrote no end: not complete."""
    if row.copies is None:
        return None
    why = tuple(row.copies.get("why") or ())
    failed = tuple(dict.fromkeys(each["native_id"] for each in row.failed_in_copy or ()))
    called = {
        each["native_id"]: each["name"] for each in row.failed_in_copy or () if each.get("name")
    }
    day = day_in(source, row.started_at)
    complete = bool(row.copies.get("complete"))
    return CopyFact(complete, day, why, failed, called, gave_way=GAVE_WAY in why)


def _fact(row: Row[*tuple[Any, ...]], at: datetime, released_at: datetime | None) -> RunFact:
    """One run that ended before `at`, as it was then."""
    verdict, reason = row.verdict, row.verdict_reason
    released = _RELEASED.match(reason or "") is not None
    published = row.finished_at if verdict is RunVerdict.PUBLISHABLE else None
    if released:
        published = released_at or row.finished_at
        reason = _RELEASED.sub("", reason, count=1)
        if published > at:
            verdict, published, released = RunVerdict.HELD, None, False
    closed = datetime.fromisoformat(row.closed["at"]) if row.closed else None
    if closed is not None and closed > at:
        closed = None
    silent = row.stopped == NO_ANSWER
    return RunFact(
        id=row.id,
        source=row.key,
        kind=row.kind,
        status=row.status,
        verdict=verdict,
        reason=reason,
        ended=row.finished_at,
        published=published,
        released=released,
        corrects=row.corrects,
        rereads=row.rereads,
        whole=row.whole,
        documents=row.parsed_count,
        listed=row.discovered_count,
        since=datetime.fromisoformat(row.since) if row.since and row.kind in DAILY else None,
        late=row.late,
        closed=closed,
        closed_why=str(row.closed["reason"] or "") if closed else "",
        unreachable=_UNREACHABLE.search(f"{reason or ''} {row.error or ''}") is not None,
        silent_host=(row.stopped_host or "") if silent else "",
        silent_requests=(row.stopped_requests or 0) if silent else 0,
    )


def _judged(row: Row[*tuple[Any, ...]], fact: RunFact) -> _Judged:
    verdict = fact.verdict or RunVerdict.QUARANTINED
    return _Judged(
        id=row.id,
        source=row.key,
        kind=row.kind,
        verdict=verdict,
        reason=fact.reason,
        corrects=row.corrects,
        reparses=row.rereads is not None,
        failed=row.failed_count,
        route=row.route,
        since=row.since,
        window=row.window,
        lacks=row.lacks,
    )


async def _overtaken(
    session: AsyncSession, runs: Sequence[tuple[Row[*tuple[Any, ...]], RunFact]]
) -> dict[int, int]:
    """For each run that is held, the first later run that published what it waits with."""
    found: dict[int, int] = {}
    for row, fact in runs:
        if fact.verdict is not RunVerdict.HELD:
            continue
        held = _judged(row, fact)
        for later_row, later in runs:
            if (
                later.source == fact.source
                and later.published is not None
                and _judged(later_row, later).overtakes(held)
                and await _came_back(session, held.id, [later.id])
            ):
                found[fact.id] = later.id
                break
    return found


@dataclass(frozen=True, slots=True)
class _Routes:
    """What a source's routes do in a backfill."""

    standing: frozenset[str]
    """Those that list what the source holds now, whatever the days given."""
    backfill: frozenset[str]
    """Those that `lawc backfill --route` takes."""

    @classmethod
    def of(cls, source: RegisteredSource) -> "_Routes":
        collector = source.create()
        standing = collector.comparable_routes() if isinstance(collector, ComparesWorks) else ()
        backfill = frozenset(route.name for route in collector.routes() if route.backfill)
        return cls(frozenset(standing), backfill)

    def used(self, recorded: str | None) -> str | None:
        """The route that a backfill read. One without `--route` records the source's daily route,
        which may not backfill at all: it read the one that does, when there is only one."""
        if recorded is not None and recorded not in self.backfill and len(self.backfill) == 1:
            return next(iter(self.backfill))
        return recorded


def _met(
    run_id: int, later: Iterable[Row[*tuple[Any, ...]]], published: Collection[int]
) -> tuple[int, int, int] | None:
    """The last published run that was started again with the files of run `run_id`, how many of
    them were on its own list, and how many there are."""
    found = None
    for row in later:
        reuse = row.reuse or {}
        if row.id in published and reuse.get("of_run") == run_id and reuse.get("staged"):
            # `fetched` counts by reason what it asked the portal for: `not_staged` was new to it.
            asked = (n for why, n in (reuse.get("fetched") or {}).items() if why != "not_staged")
            found = (row.id, reuse.get("reused", 0) + sum(asked), reuse["staged"])
    return found


def redoes(later: Row[*tuple[Any, ...]], run: Row[*tuple[Any, ...]], routes: _Routes) -> bool:
    """Whether backfill `later` did the work of backfill `run`, as far as the tables can tell: it
    read all of the same works or days on the same route. The standing routes read all that is
    in force at that moment, whatever their days say. A run that was killed stores no route, so
    nothing shows that another did its work."""
    if (
        later.id <= run.id
        or later.key != run.key
        or later.kind is not RunKind.BACKFILL
        or later.rereads is not None
        or later.corrects
    ):
        return False
    if run.route is None or routes.used(later.route) != routes.used(run.route):
        return False
    if run.route in routes.standing:
        return True
    if run.works is not None:
        return later.works is not None and set(run.works) <= set(later.works)
    if not run.window or not later.window:
        return False
    return bool(later.window[0] <= run.window[0] and later.window[-1] >= run.window[-1])


def _redone(
    row: Row[*tuple[Any, ...]], later: Iterable[Row[*tuple[Any, ...]]], routes: _Routes
) -> tuple[int, ...]:
    """The later backfills that did the work of this one. For one that read a copy, those that read
    the same copy, or for a part of one at least that part: its row names it from the start, also
    when the run was killed."""
    if row.reads is not None:
        part = row.read_works
        return tuple(
            other.id
            for other in later
            if other.id > row.id
            and other.reads == row.reads
            and (
                other.read_works is None
                or (part is not None and set(part) <= set(other.read_works))
            )
        )
    return tuple(other.id for other in later if redoes(other, row, routes))


def _again(row: Row[*tuple[Any, ...]], routes: _Routes, at: datetime) -> str:
    """What `lawc backfill` needs to do a backfill's work again."""
    if row.route is None or not (row.works or row.window):
        return ""
    # Without a route it records one that `--route` may refuse.
    words = [row.key, *(["--route", row.route] if row.route in routes.backfill else [])]
    if row.works is not None:
        # No id that means nothing to a person is in the email: the row of the run has them.
        many = len(row.works) > SHOWN or any(has_id(work) for work in row.works)
        return shlex.join([*words, "--works", *([SOME] if many else row.works)])
    today = at.astimezone(AMSTERDAM).date().isoformat()
    first, last = (
        (today, today) if row.route in routes.standing else (row.window[0], row.window[-1])
    )
    return shlex.join([*words, "--from", first, "--to", last])


def _work(row: Row[*tuple[Any, ...]], routes: _Routes) -> str:
    """What a backfill collected, for the owner to compare with another."""
    if row.route is None:
        return ""
    route = routes.used(row.route)
    if row.works is not None:
        count = len(row.works)
        return f"{route}, {'1 named work' if count == 1 else f'{count:,} named works'}"
    if row.route in routes.standing or not row.window:
        return str(route)
    return f"{route}, {row.window[0]} to {row.window[-1]}"


async def _runs(
    session: AsyncSession,
    sources: Mapping[str, RegisteredSource],
    at: datetime,
    routes: Mapping[str, _Routes],
    *,
    live: bool,
) -> tuple[tuple[RunFact, ...], tuple[GoingOn, ...], Sequence[Row[*tuple[Any, ...]]]]:
    rows = await _run_rows(session, sources, at)
    releases = await _releases(session, rows)
    ended: list[tuple[Row[*tuple[Any, ...]], RunFact]] = []
    going: list[GoingOn] = []
    for row in rows:
        goes_on = row.finished_at is None or row.finished_at > at
        if goes_on and row.finished_at is None and live and not row.locked:
            # Its process was killed: the row says `running` until the source's next run.
            stopped = RunFact(
                row.id, row.key, row.kind, RunStatus.FAILED, None, None, row.started_at
            )
            ended.append((row, stopped))
        elif goes_on or (
            row.verdict is None
            and row.copies is None  # nothing publishes it
            and row.status is RunStatus.SUCCEEDED
            and at - row.finished_at < PUBLISHING
        ):
            going.append(GoingOn(row.key, row.kind, row.started_at))
        else:
            ended.append((row, _fact(row, at, releases.get(row.id))))
    overtaken = await _overtaken(session, ended)
    backfills: defaultdict[str, list[Row[*tuple[Any, ...]]]] = defaultdict(list)
    for row in rows:
        if row.kind is RunKind.BACKFILL:
            backfills[row.key].append(row)
    published = {fact.id for _, fact in ended if fact.published is not None}
    facts = tuple(
        replace(
            fact,
            overtaken_by=overtaken.get(fact.id),
            reads_copy=row.reads is not None,
            reads_part=row.read_works is not None,
            redone_by=_redone(row, backfills[row.key], routes[row.key]),
            met=_met(row.id, backfills[row.key], published) if row.route is None else None,
            again="" if row.reads is not None else _again(row, routes[row.key], at),
            work=_work(row, routes[row.key]),
        )
        if fact.kind is RunKind.BACKFILL and not fact.corrects
        else replace(fact, overtaken_by=overtaken.get(fact.id), copy=_copy(row, sources[row.key]))
        for row, fact in ended
    )
    return facts, tuple(going), rows


def missed_runs(
    source: str,
    due: Sequence[datetime],
    started: Collection[datetime],
    published: Collection[datetime],
    until: datetime,
) -> list[MissedRun]:
    """The times in `due` at which no daily run came before the next was due. Those in a row are
    one, which ends when a later daily run is published."""
    found: list[MissedRun] = []
    in_a_row = False
    for moment, following in pairwise([*due, until]):
        # procrastinate starts a job on the minute; a clock can be a second behind.
        came = any(moment - timedelta(minutes=1) <= start < following for start in started)
        if came:
            in_a_row = False
        elif in_a_row:
            found[-1] = replace(found[-1], times=found[-1].times + 1)
        else:
            ended = min((end for end in published if end > moment), default=None)
            found.append(MissedRun(source, moment, ended))
            in_a_row = True
    return found


def _due(cron: str, zone: str, first: datetime, last: datetime) -> list[datetime]:
    """Every time that the schedule names between `first` and `last`."""
    times = croniter(cron, first.astimezone(ZoneInfo(zone)))
    due: list[datetime] = []
    while (moment := times.get_next(datetime)) <= last:
        due.append(moment.astimezone(UTC))
    return due


async def _missed(
    session: AsyncSession,
    sources: Iterable[RegisteredSource],
    rows: Sequence[Row[*tuple[Any, ...]]],
    runs: Sequence[RunFact],
    at: datetime,
) -> tuple[tuple[MissedRun, ...], frozenset[str]]:
    """The daily runs that never came, and the sources that ever had one: before its first, a
    source was not switched on."""
    first_ever = await session.execute(
        select(Source.key, func.min(Run.started_at))
        .join(Run, Run.source_id == Source.id)
        .where(Run.kind == RunKind.SCHEDULED, Run.started_at <= at)
        .group_by(Source.key)
    )
    firsts: dict[str, datetime] = {key: first for key, first in first_ever}
    found: list[MissedRun] = []
    for source in sources:
        first = firsts.get(source.key)
        if first is None or not source.config.enabled:
            continue
        schedule = source.config.schedule
        due = _due(schedule.cron, schedule.timezone, max(first, at - LOOK_BACK), at - GRACE)
        # One that was started by hand says only when it ends whether it read all the days.
        daily = {
            r.started_at
            for r in rows
            if r.key == source.key
            and (
                r.kind is RunKind.SCHEDULED
                or (r.kind in DAILY and r.finished_at is not None and not r.late)
            )
        }
        published = {
            run.published
            for run in runs
            if run.source == source.key
            and run.kind in DAILY
            and run.published is not None
            and not run.late
        }
        # Of a source that only keeps copies, a complete one is all that a daily run can give.
        published |= {
            run.ended
            for run in runs
            if run.source == source.key and run.copy is not None and run.copy.complete
        }
        found += missed_runs(source.key, due, daily, published, at)
    return tuple(found), frozenset(firsts)


_OVER_A_LIMIT = re.compile(r"(?<!\)), more than \d|unpacks to more than \d")
"""How a reader words a file that is too large for it. The reason says which limit, and the email
does not: the limits change. A file that only unpacks to many times its size ("... bytes), more
than 200") is refused for another reason."""

_SIZES = re.compile(r"unpacks to (\d+) bytes, more than (\d+)\b")
"""The same reason where it has both sizes."""
_REMOVED = re.compile(r"(renvooi text \(<\w+>\)|<\w+ wijzigactie='\w+'>) is not read yet")
"""How the reader of Dutch publications worded a change that a file shows in place, until it could
read those (W87). Runs of before have these reasons."""


_NO_ANSWER = re.compile(r"fetch \w+ for https?://(?!.*no temporary file for the response body)")
"""How the fetch layer words an answer that is no document. Another reason of a failed download is
a fault of ours, and so is a full disk."""
_ASKED_AGAIN = frozenset({"fetch", "hash_mismatch", WEB_PAGE})
"""The stages after which another run asks the portal for the document. For an address that is not
one of the source's hosts nothing is asked."""


def _why(stage: object, reason: str = "") -> Why:
    """Only a failure that the run described has a reason (its first 50). Without one, a failed
    download is not put on the portal."""
    if stage == TOO_LARGE or too_large(reason):
        return Why.TOO_LARGE
    if stage in REFUSALS:
        if _OVER_A_LIMIT.search(reason):
            return Why.TOO_LARGE
        return Why.REMOVED if _REMOVED.search(reason) else Why.UNREADABLE
    if stage == WEB_PAGE or (stage == "fetch" and _NO_ANSWER.match(reason)):
        return Why.NOT_DELIVERED
    return Why.UNKNOWN


@dataclass(frozen=True, slots=True)
class _Version:
    """Which version of which law a document is, as far as a run or a table says it."""

    law: str
    language: str | None = None
    start: date | None = None
    number: str | None = None


@dataclass(frozen=True, slots=True)
class _Lost:
    """A document that a run could not collect."""

    why: Why
    download: bool = False
    """Its download failed, in a way that another try can mend."""
    late: bool = False
    """The look-back tried it, so it changed before the days that the run read."""
    size: tuple[int, int] | None = None


def _not_collected(stats: Row[*tuple[Any, ...]]) -> dict[str, _Lost]:
    """The documents a run could not collect, and why."""
    found: dict[str, _Lost] = {}
    for part, late in ((stats.late_expressions, True), (stats.expressions, False)):
        for document, stage, *_ in part or ():
            found[str(document)] = _Lost(_why(stage), stage in _ASKED_AGAIN, late)
    found |= {str(document): _Lost(Why.NOT_LISTED) for document in stats.gone or ()}
    for part, late in ((stats.late_documents, True), (stats.documents, False)):
        for failed in part or ():
            document, stage = (
                failed.get("expression_native_id") or failed.get("native_id"),
                failed.get("stage"),
            )
            if document:
                reason = str(failed.get("reason") or "")
                why, sizes = _why(stage, reason), _SIZES.search(reason)
                download = stage in _ASKED_AGAIN and not why.refused
                size = (int(sizes[1]), int(sizes[2])) if sizes else None
                found[str(document)] = _Lost(why, download, late, size)
    return found


def _versions(stats: Row[*tuple[Any, ...]]) -> dict[str, _Version]:
    """What a run said about the documents that it could not collect."""
    found: dict[str, _Version] = {}
    for failed in (*(stats.documents or ()), *(stats.late_documents or ())):
        document, law = failed.get("expression_native_id"), failed.get("native_id")
        if document and law:
            found[str(document)] = _Version(str(law))
    for part in (stats.versions, stats.late_versions):
        for document, law, language, start, number, _ in part or ():
            found[document] = _Version(law, language, date.fromisoformat(start), number)
    return found


@dataclass(frozen=True, slots=True)
class _Held:
    """What we have of a document."""

    first: datetime
    """When we got it."""
    seen: datetime
    """When the version that we have was last downloaded."""
    changed: datetime | None
    """When its text last changed here."""
    reread: int | None
    """The last run whose stored file of it was read again."""


def _id_of(source: str) -> ScalarSelect[int]:
    """The id of a source, for a query that must be quick: with a join on the source the database
    can read the texts of every source first."""
    return select(Source.id).where(Source.key == source).scalar_subquery()


async def _held(session: AsyncSession, source: str, documents: Collection[str]) -> dict[str, _Held]:
    """What we have of each document, by the id of the document or of its work.

    A version is `observed` when its run downloaded it, and a held run is released later: then the
    time of its first change says when it went live. A correction reads the version that we had, so
    its changes are left out: they say nothing about a newer one."""
    found: dict[str, _Held] = {}
    of_source = _id_of(source)
    changes = (
        select(
            ChangeEvent.work_id,
            ChangeEvent.expression_id,
            ChangeEvent.recorded_at,
            Run.stats[REPARSE_OF].as_integer().label("reread"),
        )
        .outerjoin(Run, Run.id == ChangeEvent.run_id)
        .where(~func.coalesce(Run.stats.has_key(CORRECTS), False))
        .subquery()
    )
    # The index is on the work. Without it the database reads every change that there is, and
    # unpacks the whole `stats` of its run for each: 23 seconds for 680,000 changes.
    of_version = and_(
        changes.c.work_id == Expression.work_id, changes.c.expression_id == Expression.id
    )
    first, last = func.min(changes.c.recorded_at), func.max(changes.c.recorded_at)
    reread = func.max(changes.c.reread)
    for batch in batched(documents, _BATCH, strict=False):
        works = await session.execute(
            select(Work.native_id, Work.created_at, func.max(Expression.retrieved_at), last, reread)
            .outerjoin(Expression, Expression.work_id == Work.id)
            .outerjoin(changes, of_version)
            .where(Work.source_id == of_source, Work.native_id.in_(batch))
            .group_by(Work.id)
        )
        for document, created, seen, changed, again in works:
            found[document] = _Held(created, max(created, seen or created), changed, again)
        versions = await session.execute(
            select(
                Expression.native_id,
                func.greatest(func.min(Expression.observed_at), first),
                func.max(Expression.retrieved_at),
                last,
                reread,
            )
            .join(Work, Work.id == Expression.work_id)
            .outerjoin(changes, of_version)
            .where(Work.source_id == of_source, Expression.native_id.in_(batch))
            .group_by(Expression.native_id)
        )
        for document, came, seen, changed, again in versions:
            if document is not None:
                found[document] = _Held(came, seen, changed, again)
    return found


@dataclass(frozen=True, slots=True)
class _Failure:
    """One time that a published run could not collect a document."""

    run: int
    ended: datetime
    since: datetime
    why: Why
    download: bool = False
    """The download failed, in a way that another try can mend."""
    listed: datetime | None = None
    """It changed after this moment, since the run listed what did. None: not known."""
    size: tuple[int, int] | None = None


def _state(
    source: str, document: str, failures: Sequence[_Failure], held: _Held | None, at: datetime
) -> MissingDocument:
    """A document that failed, as it was at `at`. `failures` are in the order of the runs."""
    first, last = failures[0], failures[-1]
    if held is None or held.first > at:
        return MissingDocument(source, document, first.since, last.why, failed=last.since)
    newer = [failure for failure in failures if failure.ended > held.first]
    if held.first > first.since and not (newer and newer[-1].since > held.first):
        return MissingDocument(
            source, document, first.since, first.why, held.first, failed=last.since
        )
    # We had it, and a newer version of it failed.
    since = next((f for f in newer if f.ended > held.seen), newer[0] if newer else last)
    # It came when it was downloaded after it failed, or when the file that failed was read again.
    downloaded = last.ended < held.seen
    arrived = None
    if downloaded or (held.reread is not None and held.reread >= last.run):
        moments = (held.changed, held.seen if downloaded else None)
        arrived = next((m for m in moments if m is not None and last.ended < m <= at), None)
    return MissingDocument(
        source, document, since.since, last.why, arrived, held=True, failed=last.since
    )


@dataclass(slots=True)
class _Ours:
    """What we have of a law: its number and title, and each text, by its id, language and start."""

    number: str | None = None
    title: str | None = None
    texts: list[tuple[str | None, str, date]] = field(default_factory=list)
    withdrawn: bool = False
    """All of it, or a text of it. The look-back leaves those alone."""

    def newest(self) -> tuple[tuple[str, date], ...]:
        """The start of the newest text in each language."""
        found: dict[str, date] = {}
        for _, language, start in self.texts:
            found[language] = max(start, found.get(language, start))
        return tuple(sorted(found.items()))


@dataclass(frozen=True, slots=True)
class _Next:
    """What the next daily run of a source is sure to ask the portal for.

    It lists what changed since some hours before the last run began, and a source that looks back
    reads the works of more days (`lawc.runs.look_back`). The tables do not say when a document
    changed, only that a run listed it."""

    last: int = 0
    """The last published daily run. 0 when the next one starts from another."""
    since: datetime | None = None
    """What changed after this is listed again."""
    overlap: timedelta = timedelta()
    back: date | None = None
    """The first day of the next look-back. None when the last one did not read all that it had to,
    as the next one may not do so either."""
    left_out: frozenset[str] = frozenset()
    """What the look-back does not ask for: a run refused it, or it is another work of ours."""

    def asks(self, document: str, failures: Sequence[_Failure]) -> bool:
        """Whether it asks for a document that we do not have, after these failures of it."""
        if not failures[-1].download:
            return False
        listed = [failure.listed for failure in failures if failure.listed is not None]
        if not listed:
            return False
        # When it failed in the last run only, the run before that listed all that had changed
        # until it began, and this was not in it: so it changed after that.
        first = failures[0].run == self.last
        if first and self.since is not None and self.since <= listed[0] + self.overlap:
            return True
        if self.back is None or document in self.left_out:
            return False
        return self.back <= max(listed).astimezone(UTC).date()


async def _recorded(
    session: AsyncSession, source: str, documents: Collection[str]
) -> dict[str, _Version]:
    """What the tables say about these documents: `missing_version`, or `expression` for one that
    we have, since storing a document removes its row in the other."""
    row = MissingVersion
    of_source = _id_of(source)
    found: dict[str, _Version] = {}
    for batch in batched(documents, _BATCH, strict=False):
        stored = await session.execute(
            select(Expression.native_id, Work.native_id, Expression.language, Expression.valid_from)
            .join(Work, Work.id == Expression.work_id)
            .where(Work.source_id == of_source, Expression.native_id.in_(batch))
        )
        found |= {
            document: _Version(law, language, start)
            for document, law, language, start in stored
            if document is not None
        }
        rows = await session.execute(
            select(row.native_id, row.work_native_id, row.language, row.valid_from, row.name).where(
                row.source_id == of_source, row.native_id.in_(batch)
            )
        )
        found |= {
            document: _Version(law, language, start, number)
            for document, law, language, start, number in rows
        }
    return found


async def _have(
    session: AsyncSession, source: str, laws: Collection[str], at: datetime
) -> defaultdict[str, _Ours]:
    """What we had of these laws at `at`, without the texts that are withdrawn: nobody sees them."""
    found: defaultdict[str, _Ours] = defaultdict(_Ours)
    of_source = _id_of(source)
    # The last title wins: an English one, else the newest.
    order = (Expression.language == "en", Expression.valid_from, Expression.id)
    for batch in batched(laws, _BATCH, strict=False):
        rows = await session.execute(
            select(
                Work.native_id,
                Work.source_metadata["celex"].as_string(),
                Expression.native_id,
                Expression.language,
                Expression.valid_from,
                Expression.title,
                expression_is_visible(Expression.id, Work.id),
            )
            .join(Expression, Expression.work_id == Work.id)
            .where(
                Work.source_id == of_source,
                Work.native_id.in_(batch),
                Expression.observed_at <= at,
            )
            .order_by(*order)
        )
        for law, number, document, language, start, title, visible in rows:
            ours = found[law]
            if not visible:
                ours.withdrawn = True
                continue
            ours.number, ours.title = number or ours.number, title or ours.title
            ours.texts.append((document, language, start))
    return found


async def _next_run(
    session: AsyncSession, source: RegisteredSource, daily: Iterable[RunFact], at: datetime
) -> _Next:
    schedule = source.config.schedule
    own = [run for run in daily if run.source == source.key and not run.late]
    if not own or not source.config.enabled:
        return _Next()
    last = max(run.id for run in own)
    # Another route can miss a document, and so can a run that got too little: after such a run
    # the next one starts from an earlier one.
    found = await session.execute(
        select(Run.started_at, Run.source_id, Run.stats["look_back"]).where(
            Run.id == last, on_primary_route(source), ~Run.stats.has_key(SHORT)
        )
    )
    if (row := found.first()) is None:
        return _Next()
    started, source_id, looked = row
    overlap = timedelta(hours=schedule.overlap_hours)
    following = _Next(last, started - overlap, overlap)
    unread = ("error", "documents_waiting", "works_waiting")
    if not schedule.look_back_days or not looked or any(looked.get(part) for part in unread):
        return following
    elsewhere = looked.get("other_work_documents") or ()
    if looked.get("other_work", 0) > len(elsewhere):  # the row names the first ones only
        return following
    back = (at.astimezone(UTC) + timedelta(days=1 - schedule.look_back_days)).date()
    first = datetime.combine(back, time(), tzinfo=UTC) - timedelta(days=1) - REMEMBER_LONGER
    refused = (await tried_before(session, source_id, first)).refused.keys()
    return replace(following, back=back, left_out=frozenset(refused) | frozenset(elsewhere))


async def _told(
    session: AsyncSession,
    source: str,
    missing: Sequence[MissingDocument],
    known: Mapping[str, _Version],
    at: datetime,
) -> list[MissingDocument]:
    """These documents of a source with what a person wants to know about them: which law each
    is a version of, what that is called, and what we have of it."""
    recorded = await _recorded(session, source, [item.document for item in missing])
    versions: dict[str, _Version] = {}
    for item in missing:
        law, language, start = law_of(source, item.document)
        said = known.get(item.document)
        row = recorded.get(item.document)
        version = said if said and said.start else row or said or _Version(law)
        versions[item.document] = replace(
            version, language=version.language or language, start=version.start or start
        )
    have = await _have(session, source, {version.law for version in versions.values()}, at)
    return [
        _with_ours(source, item, versions[item.document], have[versions[item.document].law])
        for item in missing
    ]


def _with_ours(
    source: str, item: MissingDocument, version: _Version, ours: _Ours
) -> MissingDocument:
    """A document beside what we have of its law and may show."""
    itself = version.law == item.document  # a publication is its own law, with one text
    others = [text for text in ours.texts if text[0] != item.document and not itself]
    held = item.held and len(others) < len(ours.texts)  # not when the one we had is withdrawn
    newer = False
    if version.start is not None and others:
        own = [text for text in others if version.language in (None, text[1])]
        this = (version.start, label(source, item.document))
        newer = this > max(
            (start, label(source, document or "")) for document, _, start in own or others
        )
    return replace(
        item,
        law=version.law,
        named=named(source, version.law, ours.number or version.number, ours.title),
        language=version.language,
        # A publication has no versions that start on a day.
        version=None if itself else version.start,
        held=held,
        newer=newer,
        have=ours.newest(),
        asked=item.asked and not ours.withdrawn,
    )


async def _missing(
    session: AsyncSession,
    sources: Mapping[str, RegisteredSource],
    runs: Iterable[RunFact],
    since: datetime,
    at: datetime,
) -> tuple[MissingDocument, ...]:
    """What published daily runs could not collect, without what came before `since`. A backfill's
    are not here: it reads years at once, and `missing_version` keeps them (docs/data-model.md)."""
    daily = {run.id: run for run in runs if run.kind in DAILY and run.published is not None}
    late = Run.stats["look_back"]
    stats = await session.execute(
        select(
            Run.id,
            Run.stats["failed_expressions"].label("expressions"),
            late["failed_expressions"].label("late_expressions"),
            Run.stats["failed_documents"].label("documents"),
            late["failed_documents"].label("late_documents"),
            Run.stats["failed_versions"].label("versions"),
            late["failed_versions"].label("late_versions"),
            Run.stats[UNPUBLISHED]["missing"].label("gone"),
        )
        # What only a look-back could not collect is not in the count of the run.
        .where(
            Run.id.in_(daily),
            or_(
                Run.failed_count > 0,
                Run.stats.has_key(UNPUBLISHED),
                late["failed"].as_integer() > 0,
            ),
        )
        .order_by(Run.id)
    )
    failed: defaultdict[str, defaultdict[str, list[_Failure]]] = defaultdict(
        lambda: defaultdict(list)
    )
    versions: defaultdict[str, dict[str, _Version]] = defaultdict(dict)
    for row in stats:
        run = daily[row.id]
        versions[run.source] |= _versions(row)
        for document, lost in _not_collected(row).items():
            failure = _Failure(
                run.id,
                run.ended,
                run.published or run.ended,
                lost.why,
                lost.download,
                None if lost.late else run.since,
                lost.size,
            )
            failed[run.source][document].append(failure)
    found: list[MissingDocument] = []
    for source, documents in failed.items():
        following = await _next_run(session, sources[source], daily.values(), at)
        held = await _held(session, source, documents)
        states = (
            replace(
                _state(source, document, failures, held.get(document), at),
                asked=following.asks(document, failures),
                size=failures[-1].size,
            )
            for document, failures in documents.items()
        )
        told = [state for state in states if state.arrived is None or state.arrived > since]
        found += await _told(session, source, told, versions[source], at)
    return tuple(found)


def _incident(row: Incident, at: datetime) -> IncidentFact:
    """The table keeps only the state of now. One that was closed later was still open."""
    closed = row.closed_at if row.closed_at and row.closed_at <= at else None
    state = IncidentState.OPEN if row.closed_at and closed is None else row.state
    return IncidentFact(
        row.key,
        row.source_key,
        state,
        row.run_id,
        row.last_run_id,
        row.opened_at,
        closed,
        row.pr_url,
    )


async def _closed(session: AsyncSession, at: datetime) -> tuple[ClosedPortal, ...]:
    found = await session.execute(
        select(FetchHost.host, FetchHost.closed_at).where(FetchHost.closed_at <= at)
    )
    return tuple(ClosedPortal(host, closed) for host, closed in found if closed is not None)


async def _missing_if_read(
    session: AsyncSession, *arguments: Any
) -> tuple[MissingDocument, ...] | None:
    """`_missing`, or None when it fails: the owner needs the rest of the email most on a bad day.
    Its savepoint keeps the transaction usable after a query that failed."""
    try:
        async with session.begin_nested():
            return await _missing(session, *arguments)
    except Exception:
        log.exception("the missing documents could not be read, so the daily email says that")
        return None


async def _as_the_tables_say(
    session: AsyncSession, sources: Iterable[RegisteredSource], alerts: Alerts, at: datetime
) -> Alerts:
    """The alerts, where those about compared texts say what the tables say at this moment. Such an
    alert looks back ten minutes, so it would still ask the owner for what is done. When the
    figures cannot be read, the alert decides. So it does for a source of which the worker gives
    no figures (`show_sources`)."""
    found = list(alerts.found)
    for source in sources:
        if not (source.config.enabled and source.config.is_public):
            continue
        try:
            async with session.begin_nested():
                figures = await open_text_figures(session, source)
        except Exception:
            log.exception("the compared texts of %s cannot be read: its alerts decide", source.key)
            continue
        for rule, figure in TEXT_ALERTS.items():
            firing = [
                alert
                for alert in found
                if (alert.rule, alert.labels.get("source")) == (rule, source.key)
                and alert.ended is None
            ]
            count = figures.get(figure)
            if count == 0:
                found = [replace(a, ended=at) if a in firing else a for a in found]
            elif count and not firing and alerts.gap is None:  # the alert is about to fire
                found.append(AlertFact(rule, {"source": source.key}, at, None))
    return replace(alerts, found=tuple(found))


async def read_notes(
    session: AsyncSession, sources: Iterable[str], at: datetime
) -> tuple[NoteFact, ...]:
    """What was said about repairs by then, the newest first."""
    rows = await session.execute(
        select(Source.key, RepairNote)
        .join(RepairNote, RepairNote.source_id == Source.id)
        .where(Source.key.in_(sources), RepairNote.said_at <= at)
        .order_by(RepairNote.said_at.desc(), Source.key, RepairNote.about)
    )
    return tuple(
        NoteFact(key, row.about, row.who, row.what, row.said_at, row.live_at or row.live_on)
        for key, row in rows
    )


async def collect(
    sessions: async_sessionmaker[AsyncSession],
    sources: Iterable[RegisteredSource],
    alerts: Alerts,
    since: datetime,
    at: datetime,
    *,
    healer_enabled: bool = False,
    last_sent: date | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> Facts:
    """Read everything about the period from the tables."""
    by_key: Mapping[str, RegisteredSource] = {source.key: source for source in sources}
    routes = {key: _Routes.of(source) for key, source in by_key.items()}
    live = clock() - at < LIVE
    async with sessions() as session:
        await session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        # For this transaction only (`true`): the connection goes back to a pool of runs.
        await session.execute(select(func.set_config("statement_timeout", str(TIMEOUT_MS), True)))
        runs, going_on, rows = await _runs(session, by_key, at, routes, live=live)
        missed, scheduled = await _missed(session, by_key.values(), rows, runs, at)
        missing = await _missing_if_read(session, by_key, runs, since, at)
        incidents = await session.scalars(
            select(Incident)
            .where(
                Incident.opened_at <= at,
                or_(Incident.closed_at.is_(None), Incident.closed_at > since),
            )
            .order_by(Incident.id)
        )
        records = tuple(_incident(row, at) for row in incidents)
        closed = await _closed(session, at) if live else ()
        queued = await sources_in_the_queue(session) if live else frozenset(by_key)
        batch_released = frozenset(
            await session.scalars(
                select(Source.key)
                .join(FirstBatchRelease, FirstBatchRelease.source_id == Source.id)
                .where(Source.key.in_(by_key), FirstBatchRelease.released_at <= at)
            )
        )
        notes = await read_notes(session, by_key, at)
        if live:
            alerts = await _as_the_tables_say(session, by_key.values(), alerts, at)
    return Facts(
        since=since,
        at=at,
        sources=source_infos(by_key.values()),
        alerts=alerts,
        runs=runs,
        going_on=going_on,
        incidents=records,
        missed=missed,
        missing=missing or (),
        missing_known=missing is not None,
        closed=closed,
        closed_known=live,
        scheduled=scheduled,
        queued=queued,
        healer_enabled=healer_enabled,
        batch_released=batch_released,
        notes=notes,
        last_sent=last_sent,
    )

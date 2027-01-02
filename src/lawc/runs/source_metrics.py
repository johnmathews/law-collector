"""What Prometheus sees of every source, read from the tables by the worker (W66, W67).

`lawc release`, `lawc run` and a backfill container are processes that nothing scrapes, and a
counter of a run a day does not survive a deploy. So the worker reads what the runs stored, for
every registered source, scheduled or not (docs/health.md §7.2). An alert reads only
those in `ALERTED`.

There are three readings, each with its own metrics: what `source.toml` says of a source
(`FACTS`), the runs and requests, every 30 seconds (`READ`), and the documents, which take
seconds to count, every hour (`COUNTED`).

Each reading replaces the one before in one step, so a scrape sees one whole reading, and a day
that has left the window is gone. No label holds a text from the database: a reason can quote a
document (`lawc.health.causes`), and a work type without a name in `source.toml` is "other".
"""

import logging
from collections import Counter, defaultdict
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from prometheus_client import REGISTRY, CollectorRegistry
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
from prometheus_client.registry import Collector
from sqlalchemy import (
    BigInteger,
    Date,
    Row,
    and_,
    cast,
    exists,
    func,
    literal,
    or_,
    select,
    true,
    union_all,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.collectors.registry import RegisteredSource
from lawc.collectors.source_config import OTHER_TYPE
from lawc.db.models import (
    Expression,
    Run,
    RunKind,
    RunStatus,
    RunVerdict,
    Source,
    Tombstone,
    Work,
)
from lawc.db.models.copies import FetchCopy
from lawc.db.models.fetch import FetchHost, FetchSlot
from lawc.db.models.staging import StagedItem
from lawc.db.models.text_check import CheckState
from lawc.db.text_check import count_open, count_unread, unknown_names, unsaved
from lawc.health import last_good_runs
from lawc.health.causes import NONE, cause
from lawc.health.known_again import START_MOVED, UNPUBLISHED, listed_ids
from lawc.pipeline.verdicts import CORRECTS
from lawc.runs.close import CLOSED
from lawc.runs.copies import COPIES, GAVE_WAY, day_in, start_of
from lawc.runs.jobs import run_lock_held, sources_in_the_queue
from lawc.runs.rates import AMSTERDAM
from lawc.runs.reparse import REPARSE_OF
from lawc.runs.service import ABANDONED, SHORT, on_primary_route
from lawc.runs.text_check import second_reader

log = logging.getLogger("lawc.runs")

DAYS = 14
SATURDAY = 5
RECOUNT = timedelta(minutes=10)
"""Rows of one run can commit out of order, so now and then all of them are counted again."""
PUBLISHING = timedelta(days=1)
"""A finished run without a verdict counts as being published this long, then as stopped."""
CORRECTION = "correction"
FIGURES = ("documents", "changed", "failed", "unverified")
STATES = {
    RunVerdict.PUBLISHABLE: "published",
    RunVerdict.HELD: "held",
    RunVerdict.QUARANTINED: "rejected",
    RunVerdict.BLOCKED: "refused",
}
STOPPED = "stopped"
RESULTS = (*STATES.values(), STOPPED)

# The codes that a panel turns into signs and words (docs/health.md §7.2 has the table; a test
# compares them with both dashboards).
RESULT_DAYS = 7
RECENT_RUNS = 10
GOING_ON = "going on"
RESULT_CODES = {
    "published": 1,
    "held": 2,
    "rejected": 3,
    "refused": 4,
    STOPPED: 5,
    GOING_ON: 6,
}
KIND_CODES = {"scheduled": 1, "manual": 2, "backfill": 3, CORRECTION: 4}
UNKNOWN = 9
"""The code of a kind or result that has none, so that it never reads as another one."""
MAX_COMPARED = 20
"""How many published runs are read for the failures since the last whole one."""
PUBLISHED_BEFORE = 10
"""Added to the code of a day whose last run was not published, when an earlier one was."""

COUNT_TIMEOUT_MS = 50_000
"""The database gives up a count after this. The worker waits a little longer."""

READ_AT = "lawc_source_read_timestamp_seconds"
Metrics = Mapping[str, tuple[str, tuple[str, ...]]]
ALERTED: Metrics = {
    "lawc_source_start_timestamp_seconds": (
        "When the run started that the next daily run looks back from. A run that got too "
        "little, or that was not published, does not move it.",
        ("source",),
    ),
    "lawc_source_lacking": (
        "Documents that earlier runs listed and that the latest short run did not. 0 when a "
        "whole run came after it.",
        ("source",),
    ),
    "lawc_source_empty_weekdays": (
        "Weekdays in a row, up to the latest run, on which the source's runs found nothing.",
        ("source",),
    ),
    "lawc_source_never_came_back": (
        "Documents that did not come back in so many days, after which the latest whole run "
        "moved on. Absent when it lacked none.",
        ("source", "days"),
    ),
    "lawc_source_new_failures": (
        "Documents that the latest published run could not collect or read, or that an "
        "unpublished run had listed, and that no run since the last whole one had named.",
        ("source",),
    ),
    "lawc_source_differing_texts": (
        "Live texts that do not say the same as the source's file and are not settled.",
        ("source",),
    ),
    "lawc_source_uncompared_texts": (
        "Live texts of which the comparison with the source's file failed and that are not "
        "settled.",
        ("source",),
    ),
    "lawc_source_unknown_names": (
        "Marks and elements in the files of published runs that the code does not know. A run "
        "keeps 50 names at most.",
        ("source",),
    ),
    "lawc_source_last_copy_timestamp_seconds": (
        "For a source that only keeps daily copies: when its last complete copy ended. Absent "
        "before the first.",
        ("source",),
    ),
    "lawc_source_copies_since_timestamp_seconds": (
        "When the first run of such a source started, until it has a complete copy.",
        ("source",),
    ),
    "lawc_source_copy_takes_turns": (
        "1 while today's copy of such a source gave way to other runs, its next run waits, and "
        "the copy of the day before was complete. Absent otherwise.",
        ("source",),
    ),
}
"""What the alerts read, so only for a source with a schedule."""
READ: Metrics = {
    **ALERTED,
    READ_AT: (
        "When the worker last read the sources from the tables. 0 until its first reading.",
        (),
    ),
    "lawc_source_unread_texts": (
        "Live texts whose file nothing read a second time, as it is too large or of another "
        "kind, and that nobody compared by hand.",
        ("source",),
    ),
    "lawc_source_copy_failed_requests": (
        "For a source that only keeps daily copies: the requests of its latest run that got no "
        "answer.",
        ("source",),
    ),
    "lawc_source_copies": (
        "What the copies grew by on each of the last 14 days in Amsterdam: requests, and the bytes "
        "of the files that were new (new_bytes).",
        ("source", "figure", "day"),
    ),
    "lawc_source_state": (
        "1 for each source: when it is collected, what became of its latest judged run "
        "(published, held, rejected, refused, or none yet), and the check that decided. An "
        "earlier held run that still waits comes first.",
        ("source", "runs", "state", "check"),
    ),
    "lawc_source_state_run_id": ("The id of that run.", ("source",)),
    "lawc_source_last_published_timestamp_seconds": (
        "When the source's latest published run finished, of any kind.",
        ("source",),
    ),
    "lawc_source_last_daily_timestamp_seconds": (
        "When the source's latest published daily run finished. A run by hand does not count.",
        ("source",),
    ),
    "lawc_source_day_result": (
        "What became of the last run that ended on each of the last 7 days in Amsterdam, as a "
        "code. 0 is no run; plus 10 when an earlier run of that day was published.",
        ("source", "day"),
    ),
    "lawc_source_recent": (
        "The source's newest 10 runs, 01 the newest: run (id * 100 + kind * 10 + result), "
        "started, seconds, documents, changed, failed.",
        ("source", "nth", "figure"),
    ),
    "lawc_source_day": (
        "Documents of the runs that ended on each of the last 14 days in Amsterdam: read "
        "(documents), changed or withdrawn by a published run (changed), failed, unverified.",
        ("source", "kind", "figure", "day"),
    ),
    "lawc_source_day_runs": (
        "Runs that ended on each of the last 14 days in Amsterdam, by what became of them.",
        ("source", "result", "day"),
    ),
    "lawc_run_documents": (
        "What a run that is going on, or being published, has staged so far.",
        ("source", "kind"),
    ),
    "lawc_run_started_timestamp_seconds": ("When that run started.", ("source", "kind")),
    "lawc_fetch_host_requests": (
        "Requests to the portal on each of the last 14 days in Amsterdam, from every process.",
        ("portal", "day"),
    ),
    "lawc_fetch_host_asked_timestamp_seconds": (
        "When a request last went to the portal, from any process. Absent if none ever did.",
        ("portal",),
    ),
}
FACTS: Metrics = {
    "lawc_source_info": (
        "1 for each source: what its source.toml says it is.",
        (
            "source",
            "name",
            "country",
            "holds",
            "about",
            "publisher",
            "languages",
            "website",
            "site",
        ),
    ),
    "lawc_source_portal": (
        "1 for each portal that a source is collected from.",
        ("source", "portal"),
    ),
}
COUNTED_AT = "lawc_source_counted_timestamp_seconds"
COUNTED: Metrics = {
    COUNTED_AT: ("When the documents were last counted. 0 until the first count.", ()),
    "lawc_source_documents": (
        "Documents (works) that are not withdrawn, by type. Counted every hour.",
        ("source", "type", "type_name"),
    ),
    "lawc_source_texts": (
        "Texts of those documents that are not withdrawn: each version in each language.",
        ("source", "type", "type_name"),
    ),
}
METRICS: Metrics = {**READ, **FACTS, **COUNTED}
Sample = tuple[str, tuple[str, ...], float]


@dataclass(frozen=True, slots=True)
class _Counted:
    """What a run had staged up to one id, and when all of it was last counted."""

    documents: int
    last_id: int
    whole_at: datetime


_Family = CounterMetricFamily | GaugeMetricFamily


def _family(name: str) -> type[CounterMetricFamily] | type[GaugeMetricFamily]:
    """A name in `_total` is a count that somebody else keeps, such as Postgres."""
    return CounterMetricFamily if name.endswith("_total") else GaugeMetricFamily


class SourceFigures(Collector):
    """The latest reading, as Prometheus scrapes it."""

    def __init__(
        self,
        registry: CollectorRegistry | None = REGISTRY,
        metrics: Metrics = READ,
        read_at: str | None = READ_AT,
    ) -> None:
        self._metrics = metrics
        self._read_at_name = read_at
        self._families: list[_Family] = []
        self._read_at = 0.0
        self.counted: dict[int, _Counted] = {}
        self.texts: dict[str, list[Sample]] = {}
        if registry is not None:
            registry.register(self)

    def collect(self) -> Iterator[_Family]:
        return iter(self._families)

    def show(self, samples: Iterable[Sample], read_at: float) -> None:
        """Replace everything shown, in one step. A reading that was given up can still end
        later, and never replaces a newer one. 0 says that nothing is read yet."""
        if 0 < read_at < self._read_at:
            return
        self._read_at = read_at
        families: dict[str, _Family] = {
            name: _family(name)(name, text, labels=labels)
            for name, (text, labels) in self._metrics.items()
        }
        if self._read_at_name is not None:
            families[self._read_at_name].add_metric((), read_at)
        for name, labels, value in samples:
            families[name].add_metric(labels, value)
        self._families = list(families.values())


SOURCES = SourceFigures()
SOURCE_FACTS = SourceFigures(metrics=FACTS, read_at=None)
DOCUMENT_COUNTS = SourceFigures(metrics=COUNTED, read_at=COUNTED_AT)


def show_facts(sources: Iterable[RegisteredSource], figures: SourceFigures = SOURCE_FACTS) -> None:
    """Show what each source's settings say of it. No database is needed for it."""
    samples: list[Sample] = []
    for source in sources:
        about = source.config.about
        labels = (
            source.key,
            about.name,
            about.country,
            about.holds,
            about.description,
            about.publisher,
            ", ".join(about.languages),
            about.website,
            about.site,
        )
        samples.append(("lawc_source_info", labels, 1))
        samples += [("lawc_source_portal", (source.key, host), 1) for host in source.config.hosts]
    figures.show(samples, read_at=0)


async def count_documents(
    sessions: async_sessionmaker[AsyncSession],
    sources: Iterable[RegisteredSource],
    figures: SourceFigures = DOCUMENT_COUNTS,
    now: datetime | None = None,
) -> None:
    """Count the documents and texts of `sources` by type, in one statement: one moment."""
    now = now or datetime.now(UTC)
    types = {source.key: source.config.about.types for source in sources}
    withdrawn = exists().where(Tombstone.work_id == Work.id)
    documents = (
        select(
            literal("lawc_source_documents").label("metric"), Source.key, Work.type, func.count()
        )
        .join(Source, Source.id == Work.source_id)
        .where(Source.key.in_(types), ~withdrawn)
        .group_by(Source.key, Work.type)
    )
    texts = (
        select(literal("lawc_source_texts").label("metric"), Source.key, Work.type, func.count())
        .join(Source, Source.id == Work.source_id)
        .join(Expression, Expression.work_id == Work.id)
        .where(
            Source.key.in_(types),
            ~withdrawn,
            ~exists().where(Tombstone.expression_id == Expression.id),
        )
        .group_by(Source.key, Work.type)
    )
    async with sessions() as session:
        # For this transaction only (`true`): the connection goes back to a pool of runs.
        limit = str(COUNT_TIMEOUT_MS)
        await session.execute(select(func.set_config("statement_timeout", limit, True)))
        found = (await session.execute(union_all(documents, texts))).all()
    counts: Counter[tuple[str, tuple[str, str, str]]] = Counter()
    for metric, key, work_type, count in found:
        named = types[key].get(work_type)
        # The type itself is text from the database, so an unknown one is not a label.
        kind = (work_type, named) if named is not None else (OTHER_TYPE, OTHER_TYPE)
        counts[metric, (key, *kind)] += count
    figures.show([(metric, labels, n) for (metric, labels), n in counts.items()], now.timestamp())


async def show_sources(
    sessions: async_sessionmaker[AsyncSession],
    sources: Iterable[RegisteredSource],
    hosts: Iterable[str],
    figures: SourceFigures = SOURCES,
    now: datetime | None = None,
) -> None:
    """Read every figure of `sources` and `hosts`, then show them together."""
    now = now or datetime.now(UTC)
    by_key = {source.key: source for source in sources}
    today = now.astimezone(AMSTERDAM).date()
    days = [today - timedelta(days=ago) for ago in range(DAYS)]
    async with sessions() as session:
        samples = [
            *await _states(session, by_key),
            *await _days(session, by_key, days, now),
            *await _going_on(session, by_key, figures, now),
            *await _recent(session, by_key, figures, now),
            *await _requests(session, list(hosts), days),
        ]
        for source in by_key.values():
            if source.config.enabled and source.config.collect_only:
                samples += await _copies(session, source, days, now)
            elif source.config.enabled:
                samples += await _lists(session, source)
                samples += await _new_failures(session, source)
            if source.config.enabled and source.config.is_public:
                samples += await _texts_or_before(session, source, figures)
    figures.show(samples, now.timestamp())


def _start(days: list[date]) -> datetime:
    return datetime.combine(days[-1], time(), AMSTERDAM)


def _collected(source: RegisteredSource) -> str:
    """When the worker collects the source, in words. Only "daily at" names a source that has to
    publish every day, which the dashboard calls late when it does not."""
    copied = "copied " if source.config.collect_only else ""
    if not source.config.enabled:
        return f"{copied}by hand"
    schedule = source.config.schedule
    minute, hour, *rest = schedule.cron.split()
    plain = minute.isdigit() and hour.isdigit() and rest == ["*"] * 3
    if plain:
        zone = schedule.timezone
        city = "" if zone == AMSTERDAM.key else f" {zone.rpartition('/')[2].replace('_', ' ')} time"
        return f"{copied or 'daily '}at {int(hour):02}:{int(minute):02}{city}"
    return f"{copied}on a schedule"


@dataclass(frozen=True, slots=True)
class _Judged:
    """A run with a verdict, and what it covered."""

    id: int
    source: str
    kind: RunKind
    verdict: RunVerdict
    reason: str | None
    corrects: bool
    reparses: bool
    failed: int
    route: str | None
    since: str | None
    window: list[str] | None
    lacks: bool
    """Its list lacked documents that earlier runs had listed."""

    def overtakes(self, held: "_Judged") -> bool:
        """This run published what `held` waits with: it is a later one that read all of at
        least the same days on the same route, or for a correction, a later correction (which
        `release_run` refuses to go behind). When the tables cannot tell, it did not.

        A re-parse has the route and window of its run and reads only what had failed there. A
        run that got too little can lack just what the held one found, and so can one that lacks
        a few documents (`_came_back`)."""
        if self.id < held.id or self.verdict is not RunVerdict.PUBLISHABLE:
            return False
        if self.corrects or held.corrects:
            return self.corrects and held.corrects
        if self.reparses or self.failed or self.lacks or self.route != held.route:
            return False
        if self.window and held.window:
            return self.window[0] <= held.window[0] and self.window[-1] >= held.window[-1]
        if self.window or held.window or not self.since or not held.since:
            return False
        if RunKind.BACKFILL in (self.kind, held.kind):
            return False
        return datetime.fromisoformat(self.since) <= datetime.fromisoformat(held.since)


async def _came_back(session: AsyncSession, held: int, later: Collection[int]) -> bool:
    """Whether one of the `later` runs listed every document that the held run had listed. A
    row from before W77 and that of a backfill have no list, so there the days decide."""
    lists = select(Run.stats["listed"])
    listed = await session.scalar(lists.where(Run.id == held))
    if listed is None:
        return True
    if listed["cut"]:
        return False
    due = listed_ids(listed, "again", "other")
    for run_id in later:  # one at a time: a list can hold 10,000 ids
        its = await session.scalar(lists.where(Run.id == run_id))
        if due <= listed_ids(its, "again", "other"):
            return True
    return False


async def _judged(session: AsyncSession, keys: Collection[str]) -> dict[str, _Judged]:
    """The run that each source's state is about: the newest held run that still waits, else
    the latest judged run. A held run waits until it is released, also behind a later run, or
    until a person closed it (`lawc runs close`): then it counts no more."""
    waits = and_(Run.verdict == RunVerdict.HELD, ~Run.stats.has_key(CLOSED))
    judged = or_(Run.verdict != RunVerdict.HELD, waits)
    latest = select(func.max(Run.id)).where(judged).group_by(Run.source_id)
    held = select(Run.id).where(waits)
    first_held = (
        select(Run.source_id, func.min(Run.id).label("id"))
        .where(waits)
        .group_by(Run.source_id)
        .subquery()
    )
    published_since = (
        select(Run.id)
        .join(first_held, first_held.c.source_id == Run.source_id)
        .where(Run.verdict == RunVerdict.PUBLISHABLE, Run.id > first_held.c.id)
    )
    found = await session.execute(
        select(
            Run.id,
            Source.key,
            Run.kind,
            Run.verdict,
            Run.verdict_reason,
            Run.stats.has_key(CORRECTS),
            Run.stats.has_key(REPARSE_OF),
            Run.failed_count,
            Run.stats["route"].astext,
            Run.stats["since"].astext,
            Run.stats["window"],
            or_(Run.stats.has_key(SHORT), Run.stats.has_key(START_MOVED)),
        )
        .join(Source, Source.id == Run.source_id)
        .where(Run.id.in_(union_all(latest, held, published_since)), Source.key.in_(keys))
        .order_by(Run.id)
    )
    runs = [_Judged(*row) for row in found]
    shown = {run.source: run for run in runs}
    for run in runs:
        if run.verdict is not RunVerdict.HELD:
            continue
        later = [r.id for r in runs if r.source == run.source and r.overtakes(run)]
        if not later or not await _came_back(session, run.id, later):
            shown[run.source] = run
    return shown


async def _states(session: AsyncSession, sources: Mapping[str, RegisteredSource]) -> list[Sample]:
    judged = await _judged(session, sources)
    samples: list[Sample] = []
    for key, source in sources.items():
        state, check = "none", NONE
        if (run := judged.get(key)) is not None:
            state = STATES[run.verdict]
            check = cause(run.verdict, run.reason, corrects=run.corrects)
            samples.append(("lawc_source_state_run_id", (key,), run.id))
        samples.append(("lawc_source_state", (key, _collected(source), state, check), 1))
    for key, finished in (await last_good_runs(session, sources)).items():
        name = "lawc_source_last_published_timestamp_seconds"
        samples.append((name, (key,), finished.timestamp()))
    daily = await session.execute(
        select(Source.key, func.max(Run.finished_at))
        .join(Run, Run.source_id == Source.id)
        .where(
            Source.key.in_(sources),
            Run.kind == RunKind.SCHEDULED,
            Run.verdict == RunVerdict.PUBLISHABLE,
        )
        .group_by(Source.key)
    )
    samples += [
        ("lawc_source_last_daily_timestamp_seconds", (key,), finished.timestamp())
        for key, finished in daily
        if finished is not None
    ]
    return samples


async def _lists(session: AsyncSession, source: RegisteredSource) -> list[Sample]:
    """What the source's lists lacked since the run that last moved its start; without one, since
    the source's first run, which the start then counts from."""
    key = source.key
    published = (
        select(Run.started_at, Run.stats[SHORT], Run.stats[START_MOVED], Run.discovered_count)
        .join(Source, Source.id == Run.source_id)
        .where(
            Source.key == key,
            Run.status == RunStatus.SUCCEEDED,
            Run.verdict == RunVerdict.PUBLISHABLE,
            Run.kind != RunKind.BACKFILL,
            on_primary_route(source),
        )
    )
    whole = published.where(Run.stats[SHORT].is_(None)).order_by(Run.started_at.desc()).limit(1)
    if (last := (await session.execute(whole)).first()) is not None:
        begun, _, moved, _ = last
        after = published.where(Run.started_at > begun)
    else:
        oldest = published.order_by(Run.started_at).limit(1)
        if (first := await session.scalar(oldest)) is None:
            return []
        begun, moved, after = first, None, published
    zone = ZoneInfo(source.config.schedule.timezone)
    lacking, empty = 0, set[date]()
    for started, short, _, found in await session.execute(after.order_by(Run.started_at)):
        if short["why"] == "late":
            continue
        if short["why"] == "missing":
            lacking = short["due"] - short["back"]
        if found:
            empty.clear()
        elif (day := started.astimezone(zone).date()).weekday() < SATURDAY:
            empty.add(day)
    samples: list[Sample] = [
        ("lawc_source_start_timestamp_seconds", (key,), begun.timestamp()),
        ("lawc_source_lacking", (key,), lacking),
        ("lawc_source_empty_weekdays", (key,), len(empty)),
    ]
    if moved is not None:
        never = ("lawc_source_never_came_back", (key, str(moved["days"])), moved["count"])
        samples.append(never)
    return samples


async def _copies(
    session: AsyncSession, source: RegisteredSource, days: list[date], now: datetime
) -> list[Sample]:
    """What a source has that only keeps daily copies, since it last published: a switch from
    publishing to copying misses no copy of before. A run that was killed wrote no counts."""
    key, copies = source.key, Run.stats[COPIES]
    published = (
        select(func.max(Run.started_at))
        .join(Source, Source.id == Run.source_id)
        .where(
            Source.key == key,
            Run.verdict == RunVerdict.PUBLISHABLE,
            Run.kind != RunKind.BACKFILL,
        )
        .scalar_subquery()
    )
    runs = (
        select(
            Run.started_at,
            Run.finished_at,
            copies["failed"].as_integer().label("failed"),
        )
        .join(Source, Source.id == Run.source_id)
        .where(
            Source.key == key,
            Run.stats.has_key(COPIES),
            or_(published.is_(None), Run.started_at > published),
        )
    )
    newest = runs.order_by(Run.id.desc()).limit(1)
    complete = copies["complete"].as_boolean()
    samples: list[Sample] = []
    if (whole := (await session.execute(newest.where(complete))).first()) is not None:
        ended = whole.finished_at.timestamp()
        samples.append(("lawc_source_last_copy_timestamp_seconds", (key,), ended))
    elif (first := (await session.execute(runs.order_by(Run.id).limit(1))).first()) is not None:
        began = first.started_at.timestamp()
        samples.append(("lawc_source_copies_since_timestamp_seconds", (key,), began))
    today = day_in(source, now)
    if whole is not None and day_in(source, whole.started_at) == today - timedelta(days=1):
        # Not only the newest one: a deploy can cut a turn short, and the next goes on all the same.
        turns = runs.where(
            Run.started_at >= start_of(source, today), copies["why"].contains([GAVE_WAY])
        )
        gave_way = (await session.execute(turns.limit(1))).first() is not None
        if gave_way and key in await sources_in_the_queue(session):
            samples.append(("lawc_source_copy_takes_turns", (key,), 1))
    counted = (await session.execute(newest.where(copies.has_key("failed")))).first()
    if counted is None:
        return samples
    samples.append(("lawc_source_copy_failed_requests", (key,), counted.failed))
    figures = ("requests", "new_bytes")
    day = cast(func.timezone(AMSTERDAM.key, Run.finished_at), Date).label("day")
    grown = {
        row.day: row
        for row in await session.execute(
            select(
                day,
                *(func.sum(cast(copies[name].astext, BigInteger)).label(name) for name in figures),
            )
            .join(Source, Source.id == Run.source_id)
            .where(Source.key == key, Run.stats.has_key(COPIES), Run.finished_at >= _start(days))
            .group_by(day)
        )
    }
    samples += [
        (
            "lawc_source_copies",
            (key, name, each.isoformat()),
            (getattr(grown[each], name) or 0) if each in grown else 0,
        )
        for name in figures
        for each in days
    ]
    return samples


def _failed(*lists: list[Any] | None, named: list[Any] | None) -> set[str]:
    """The documents that a run could not collect or read: `failed_expressions` of its normal
    part and its look-back, and those without an expression id by the id of their work."""
    found = {str(expression) for each in lists for expression, *_ in each or ()}
    return found | {
        str(document["native_id"])
        for document in named or ()
        if "native_id" in document and document.get("expression_native_id") is None
    }


async def _texts_or_before(
    session: AsyncSession, source: RegisteredSource, figures: SourceFigures
) -> list[Sample]:
    """`_texts`. A fault in it may not stop the other figures: these keep their values then."""
    try:
        async with session.begin_nested():
            figures.texts[source.key] = await _texts(session, source)
    except Exception:
        log.exception("the figures of the compared texts of %s cannot be read", source.key)
    return figures.texts.get(source.key, [])


async def open_text_figures(session: AsyncSession, source: RegisteredSource) -> dict[str, int]:
    """How many published texts differ from their file, and how many could not be compared, by the
    name of the metric. The daily email asks this too, so the two cannot differ. Empty for a source
    that compares nothing."""
    if second_reader(source) is None:
        return {}
    still_open = await count_open(session, source.key)
    not_written = {
        finding.native_id
        for findings in (await unsaved(session, source.key)).values()
        for finding in findings
        if finding.state is CheckState.FAILED
    }
    return {
        "lawc_source_differing_texts": still_open.get(CheckState.DIFFERS, 0),
        "lawc_source_uncompared_texts": still_open.get(CheckState.FAILED, 0) + len(not_written),
    }


async def _texts(session: AsyncSession, source: RegisteredSource) -> list[Sample]:
    """What the comparisons of the texts with their files say (`lawc.runs.text_check`), of all
    published runs: each figure falls only when a text or a name is settled. None for a source
    that compares nothing."""
    reader = second_reader(source)
    if reader is None:
        return []
    names, _ = await unknown_names(session, source.key)
    unknown = [name for name in names if not reader.is_known(name)]
    figures = await open_text_figures(session, source)
    label = (source.key,)
    return [
        *((name, label, count) for name, count in figures.items()),
        ("lawc_source_unread_texts", label, await count_unread(session, source.key)),
        ("lawc_source_unknown_names", label, len(unknown)),
    ]


async def _new_failures(session: AsyncSession, source: RegisteredSource) -> list[Sample]:
    """A document that cannot be collected fails again each day that it is in the window, so
    only one that did not fail in the published runs since the last whole one counts: a run that
    got too little may not have met it. A run in between that was held or quarantined set off no
    alert about its documents."""
    published = (
        select(
            Run.stats["failed_expressions"],
            Run.stats["look_back"]["failed_expressions"],
            Run.stats["failed_documents"],
            Run.stats[UNPUBLISHED]["missing"],
            Run.stats.has_key(SHORT),
        )
        .join(Source, Source.id == Run.source_id)
        .where(
            Source.key == source.key,
            Run.verdict == RunVerdict.PUBLISHABLE,
            Run.kind != RunKind.BACKFILL,
        )
        .order_by(Run.started_at.desc())
        .limit(MAX_COMPARED)
    )
    runs = (await session.execute(published)).all()
    if not runs:
        return []
    normal, look_back, named, gone, _ = runs[0]
    new = _failed(normal, look_back, named=named).union(gone or ())
    for normal, look_back, named, gone, short in runs[1:]:
        new -= _failed(normal, look_back, named=named).union(gone or ())
        if not short:
            break
    return [("lawc_source_new_failures", (source.key,), len(new))]


def _result(run: Row[tuple[object, ...]], now: datetime) -> str | None:
    """What became of a finished run; None while it is being published."""
    if run.verdict is not None:
        return STATES[run.verdict]
    if run.status is RunStatus.SUCCEEDED and now - run.finished_at < PUBLISHING:
        return None
    return STOPPED


def day_code(results: Sequence[str]) -> int:
    """One number for a day's runs, in the order they ended: what became of the last one, and
    whether an earlier one was published when that one was not."""
    if not results:
        return 0
    *earlier, last = results
    hidden = last != "published" and "published" in earlier
    return RESULT_CODES.get(last, UNKNOWN) + (PUBLISHED_BEFORE if hidden else 0)


def run_code(run_id: int, kind: str, result: str) -> int:
    """A run's id, kind and result in one number; a panel takes it apart again."""
    return run_id * 100 + KIND_CODES.get(kind, UNKNOWN) * 10 + RESULT_CODES.get(result, UNKNOWN)


async def _days(
    session: AsyncSession, keys: Collection[str], days: list[date], now: datetime
) -> list[Sample]:
    """The figures per day, with a 0 for a day without: a graph needs every day. A kind of run
    that a source did not have in these days has no series."""
    documents: Counter[tuple[str, str, str, date]] = Counter()
    runs: Counter[tuple[str, str, date]] = Counter()
    kinds: set[tuple[str, str]] = set()
    ended: defaultdict[tuple[str, date], list[str]] = defaultdict(list)
    for run in await session.execute(
        select(
            Source.key,
            Run.kind,
            Run.status,
            Run.verdict,
            Run.finished_at,
            Run.parsed_count,
            Run.changed_count,
            Run.failed_count,
            Run.stats["unverified"].astext.label("unverified"),
            Run.stats.has_key(CORRECTS).label("corrects"),
        )
        .join(Source, Source.id == Run.source_id)
        .where(Source.key.in_(keys), Run.finished_at >= _start(days), ~Run.stats.has_key(COPIES))
        .order_by(Run.finished_at, Run.id)
    ):
        result, day = _result(run, now), run.finished_at.astimezone(AMSTERDAM).date()
        if result is None or day not in days:
            continue
        kind = CORRECTION if run.corrects else run.kind.value
        kinds.add((run.key, kind))
        runs[run.key, result, day] += 1
        ended[run.key, day].append(result)
        changed = run.changed_count if run.verdict is RunVerdict.PUBLISHABLE else 0
        values = (run.parsed_count, changed, run.failed_count, int(run.unverified or 0))
        for figure, value in zip(FIGURES, values, strict=True):
            documents[run.key, kind, figure, day] += value
    return [
        *(
            (
                "lawc_source_day",
                (key, kind, figure, day.isoformat()),
                documents[key, kind, figure, day],
            )
            for key, kind in sorted(kinds)
            for figure in FIGURES
            for day in days
        ),
        *(
            ("lawc_source_day_runs", (key, result, day.isoformat()), runs[key, result, day])
            for key in sorted({key for key, _ in kinds})
            for result in RESULTS
            for day in days
        ),
        *(
            ("lawc_source_day_result", (key, day.isoformat()), day_code(ended[key, day]))
            for key in keys
            for day in days[:RESULT_DAYS]
        ),
    ]


async def _going_on(
    session: AsyncSession, keys: Collection[str], figures: SourceFigures, now: datetime
) -> list[Sample]:
    """The runs that collect or are being published: of one source and kind, the newest.
    The row of a run whose process was killed says `running` until the source's next run, so
    one counts only while the source's run lock is held.
    A correction is marked when it finishes, so until then it is a backfill here."""
    found = await session.execute(
        select(
            Source.key, Run.id, Run.kind, Run.started_at, Run.stats.has_key(COPIES).label("copies")
        )
        .join(Source, Source.id == Run.source_id)
        .where(
            Source.key.in_(keys),
            or_(
                and_(Run.status == RunStatus.RUNNING, run_lock_held(Run.source_id)),
                and_(
                    Run.status == RunStatus.SUCCEEDED,
                    Run.verdict.is_(None),
                    ~Run.stats.has_key(COPIES),  # nothing publishes it
                    Run.finished_at > now - PUBLISHING,
                ),
            ),
        )
        .order_by(Run.id)
    )
    newest = {(run.key, run.kind.value): run for run in found}
    samples: list[Sample] = []
    counted: dict[int, _Counted] = {}
    for labels, run in newest.items():
        # Staged rows also while it is published: any other figure could be lower, and a gauge
        # that drops reads as a new run in the column of the last hour.
        before = figures.counted.get(run.id)
        if run.copies:  # it stages nothing, and keeps a row for each answer
            kept = select(func.count()).where(FetchCopy.run_id == run.id)
            counted[run.id] = _Counted(await session.scalar(kept) or 0, 0, now)
        else:
            counted[run.id] = await _count(session, run.id, before, now)
        samples.append(("lawc_run_documents", labels, counted[run.id].documents))
        samples.append(("lawc_run_started_timestamp_seconds", labels, run.started_at.timestamp()))
    figures.counted = counted
    return samples


async def _recent(
    session: AsyncSession, keys: Collection[str], figures: SourceFigures, now: datetime
) -> list[Sample]:
    """The newest runs of each source. The label is a place in the list and not a run id, so a
    new run makes no new series.

    A run writes its counts and its end when it stops. One whose process was killed wrote
    neither (its stats have no route): the source's next run or a person closed its row later.
    So how long it took and what it read are not known, and have no series."""
    newest = (
        select(
            Run.id,
            Run.kind,
            Run.status,
            Run.verdict,
            Run.started_at,
            Run.finished_at,
            Run.parsed_count,
            Run.changed_count,
            Run.failed_count,
            Run.stats.has_key(CORRECTS).label("corrects"),
            or_(
                Run.error == ABANDONED,
                and_(Run.status == RunStatus.CANCELLED, ~Run.stats.has_key("route")),
            ).label("closed_later"),
        )
        .where(Run.source_id == Source.id, ~Run.stats.has_key(COPIES))
        .order_by(Run.started_at.desc(), Run.id.desc())
        .limit(RECENT_RUNS)
        .lateral("newest")
    )
    found = await session.execute(
        select(Source.key, run_lock_held(Source.id).label("at_work"), newest)
        .join(newest, true())
        .where(Source.key.in_(keys))
        .order_by(Source.key, newest.c.started_at.desc(), newest.c.id.desc())
    )
    samples: list[Sample] = []
    places: Counter[str] = Counter()
    for run in found:
        if run.status is RunStatus.RUNNING:
            result = GOING_ON if run.at_work else STOPPED
        else:
            result = _result(run, now) or GOING_ON
        values = {
            "run": run_code(run.id, CORRECTION if run.corrects else run.kind.value, result),
            "started": run.started_at.timestamp(),
            "changed": run.changed_count if run.verdict is RunVerdict.PUBLISHABLE else 0,
        }
        if run.finished_at is not None and not run.closed_later:
            values["seconds"] = (run.finished_at - run.started_at).total_seconds()
            values |= {"documents": run.parsed_count, "failed": run.failed_count}
        elif result == GOING_ON:
            values["seconds"] = (now - run.started_at).total_seconds()
            if (staged := figures.counted.get(run.id)) is not None:
                values["documents"] = staged.documents
        places[run.key] += 1
        nth = f"{places[run.key]:02}"
        samples += [
            ("lawc_source_recent", (run.key, nth, figure), value)
            for figure, value in values.items()
        ]
    return samples


async def _count(
    session: AsyncSession, run_id: int, before: _Counted | None, now: datetime
) -> _Counted:
    """Count what the run staged since the last reading; now and then, all of it."""
    if before is None or now - before.whole_at >= RECOUNT:
        before = _Counted(0, 0, now)
    count, last_id = (
        await session.execute(
            select(func.count(), func.max(StagedItem.id)).where(
                StagedItem.run_id == run_id, StagedItem.id > before.last_id
            )
        )
    ).one()
    return _Counted(before.documents + count, last_id or before.last_id, before.whole_at)


async def _requests(session: AsyncSession, hosts: list[str], days: list[date]) -> list[Sample]:
    local_day = cast(func.timezone(AMSTERDAM.key, FetchSlot.started_at), Date)
    found = await session.execute(
        select(FetchSlot.host, local_day, func.sum(FetchSlot.requests))
        .where(FetchSlot.host.in_(hosts), FetchSlot.started_at >= _start(days))
        .group_by(FetchSlot.host, local_day)
    )
    requests = {(host, day): count for host, day, count in found}
    asked = await session.execute(
        select(FetchHost.host, FetchHost.last_at).where(FetchHost.host.in_(hosts))
    )
    return [
        *(
            ("lawc_fetch_host_requests", (host, day.isoformat()), requests.get((host, day), 0))
            for host in hosts
            for day in days
        ),
        *(
            ("lawc_fetch_host_asked_timestamp_seconds", (host,), at.timestamp())
            for host, at in asked
            if at is not None
        ),
    ]

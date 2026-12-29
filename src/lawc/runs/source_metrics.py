"""What Prometheus sees of every source, read from the tables by the worker (W66).

`lawc release`, `lawc run` and a backfill container are processes that nothing scrapes, and a
counter of a run a day does not survive a deploy. So the worker reads what the runs stored, for
every registered source, scheduled or not (docs/health.md §7.2). No alert reads these metrics.

Each reading replaces the one before in one step, so a scrape sees one whole reading, and a day
that has left the window is gone. No label holds a text from the database: a reason can quote a
document (`lawc.health.causes`).
"""

from collections import Counter
from collections.abc import Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from prometheus_client import REGISTRY, CollectorRegistry
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector
from sqlalchemy import Date, Row, and_, cast, func, or_, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Run, RunKind, RunStatus, RunVerdict, Source
from lawc.db.models.fetch import FetchHost, FetchSlot
from lawc.db.models.staging import StagedItem
from lawc.health import last_good_runs
from lawc.health.causes import NONE, cause
from lawc.pipeline.verdicts import CORRECTS
from lawc.runs.jobs import run_lock_held
from lawc.runs.rates import AMSTERDAM
from lawc.runs.reparse import REPARSE_OF

DAYS = 14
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

READ_AT = "lawc_source_read_timestamp_seconds"
METRICS: Mapping[str, tuple[str, tuple[str, ...]]] = {
    READ_AT: (
        "When the worker last read the sources from the tables. 0 until its first reading.",
        (),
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
Sample = tuple[str, tuple[str, ...], float]


@dataclass(frozen=True, slots=True)
class _Counted:
    """What a run had staged up to one id, and when all of it was last counted."""

    documents: int
    last_id: int
    whole_at: datetime


class SourceFigures(Collector):
    """The latest reading, as Prometheus scrapes it."""

    def __init__(self, registry: CollectorRegistry | None = REGISTRY) -> None:
        self._families: list[GaugeMetricFamily] = []
        self._read_at = 0.0
        self.counted: dict[int, _Counted] = {}
        if registry is not None:
            registry.register(self)

    def collect(self) -> Iterator[GaugeMetricFamily]:
        return iter(self._families)

    def show(self, samples: Iterable[Sample], read_at: float) -> None:
        """Replace everything shown, in one step. A reading that was given up can still end
        later, and never replaces a newer one. 0 says that nothing is read yet."""
        if 0 < read_at < self._read_at:
            return
        self._read_at = read_at
        families = {
            name: GaugeMetricFamily(name, text, labels=labels)
            for name, (text, labels) in METRICS.items()
        }
        families[READ_AT].add_metric((), read_at)
        for name, labels, value in samples:
            families[name].add_metric(labels, value)
        self._families = list(families.values())


SOURCES = SourceFigures()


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
            *await _requests(session, list(hosts), days),
        ]
    figures.show(samples, now.timestamp())


def _start(days: list[date]) -> datetime:
    return datetime.combine(days[-1], time(), AMSTERDAM)


def _collected(source: RegisteredSource) -> str:
    """When the worker collects the source, in words."""
    if not source.config.enabled:
        return "by hand"
    schedule = source.config.schedule
    minute, hour, *rest = schedule.cron.split()
    plain = minute.isdigit() and hour.isdigit() and rest == ["*"] * 3
    if plain and schedule.timezone == AMSTERDAM.key:
        return f"daily at {int(hour):02}:{int(minute):02}"
    return "on a schedule"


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

    def overtakes(self, held: "_Judged") -> bool:
        """This run published what `held` waits with: it is a later one that read all of at
        least the same days on the same route, or for a correction, a later correction (which
        `release_run` refuses to go behind). When the tables cannot tell, it did not.

        A re-parse has the route and window of its run and reads only what had failed there."""
        if self.id < held.id or self.verdict is not RunVerdict.PUBLISHABLE:
            return False
        if self.corrects or held.corrects:
            return self.corrects and held.corrects
        if self.reparses or self.failed or self.route != held.route:
            return False
        if self.window and held.window:
            return self.window[0] <= held.window[0] and self.window[-1] >= held.window[-1]
        if self.window or held.window or not self.since or not held.since:
            return False
        if RunKind.BACKFILL in (self.kind, held.kind):
            return False
        return datetime.fromisoformat(self.since) <= datetime.fromisoformat(held.since)


async def _judged(session: AsyncSession, keys: Collection[str]) -> dict[str, _Judged]:
    """The run that each source's state is about: the newest held run that still waits, else
    the latest judged run. A held run waits until it is released, also behind a later run."""
    latest = select(func.max(Run.id)).where(Run.verdict.is_not(None)).group_by(Run.source_id)
    held = select(Run.id).where(Run.verdict == RunVerdict.HELD)
    first_held = (
        select(Run.source_id, func.min(Run.id).label("id"))
        .where(Run.verdict == RunVerdict.HELD)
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
        )
        .join(Source, Source.id == Run.source_id)
        .where(Run.id.in_(union_all(latest, held, published_since)), Source.key.in_(keys))
        .order_by(Run.id)
    )
    runs = [_Judged(*row) for row in found]
    shown = {run.source: run for run in runs}
    for run in runs:
        later = (other for other in runs if other.source == run.source)
        if run.verdict is RunVerdict.HELD and not any(other.overtakes(run) for other in later):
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
    return samples


def _result(run: Row[tuple[object, ...]], now: datetime) -> str | None:
    """What became of a finished run; None while it is being published."""
    if run.verdict is not None:
        return STATES[run.verdict]
    if run.status is RunStatus.SUCCEEDED and now - run.finished_at < PUBLISHING:
        return None
    return STOPPED


async def _days(
    session: AsyncSession, keys: Collection[str], days: list[date], now: datetime
) -> list[Sample]:
    """The figures per day, with a 0 for a day without: a graph needs every day. A kind of run
    that a source did not have in these days has no series."""
    documents: Counter[tuple[str, str, str, date]] = Counter()
    runs: Counter[tuple[str, str, date]] = Counter()
    kinds: set[tuple[str, str]] = set()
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
        .where(Source.key.in_(keys), Run.finished_at >= _start(days))
    ):
        result, day = _result(run, now), run.finished_at.astimezone(AMSTERDAM).date()
        if result is None or day not in days:
            continue
        kind = CORRECTION if run.corrects else run.kind.value
        kinds.add((run.key, kind))
        runs[run.key, result, day] += 1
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
    ]


async def _going_on(
    session: AsyncSession, keys: Collection[str], figures: SourceFigures, now: datetime
) -> list[Sample]:
    """The runs that collect or are being published: of one source and kind, the newest.
    The row of a run whose process was killed says `running` until the source's next run, so
    one counts only while the source's run lock is held.
    A correction is marked when it finishes, so until then it is a backfill here."""
    found = await session.execute(
        select(Source.key, Run.id, Run.kind, Run.started_at)
        .join(Source, Source.id == Run.source_id)
        .where(
            Source.key.in_(keys),
            or_(
                and_(Run.status == RunStatus.RUNNING, run_lock_held(Run.source_id)),
                and_(
                    Run.status == RunStatus.SUCCEEDED,
                    Run.verdict.is_(None),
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
        counted[run.id] = await _count(session, run.id, figures.counted.get(run.id), now)
        samples.append(("lawc_run_documents", labels, counted[run.id].documents))
        samples.append(("lawc_run_started_timestamp_seconds", labels, run.started_at.timestamp()))
    figures.counted = counted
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

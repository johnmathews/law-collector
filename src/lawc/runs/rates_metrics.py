"""What Prometheus sees of each portal's pace, read from the tables by the worker.

A backfill container is not scraped, so the worker reads for everybody what the containers
wrote (docs/fetch-layer.md §6). Grafana's alerts take their texts from two of the metrics:
the words are made here, where a test can read them.
"""

from collections.abc import Iterable, Mapping
from datetime import timedelta

from prometheus_client import Gauge
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.db.models.fetch import FetchHost, FetchHostEvent, FetchHostEventKind, FetchSlot
from lawc.fetch import HostPolicy, rules
from lawc.runs.rates import AtRate, HostRate, by_rate, overview, when

LONG_PAUSE_SECONDS = 3600
"""A run waits this long for a portal (`RUN_PATIENCE`): the alert "long pause" starts here."""
RESULT_SHOWN = timedelta(hours=3)
"""Long enough for a deploy in between, and shorter than Grafana's first reminder."""
RESULT_SETTLES = timedelta(minutes=1)
"""Requests at the trial's rate can still be on their way when it ends. The message is a label,
so one that changed would arrive as a second message."""
COMPARED_WITH = timedelta(days=30)
CAUSE_LIMIT = 200
_KINDS = ("server_errors", "no_answer", "pauses", "refusals")

HOST_CLOSED = Gauge(
    "lawc_fetch_host_closed",
    "1 while no request may go to the portal (fetch_host.closed_at), else 0.",
    ["portal"],
)
HOST_RATE = Gauge(
    "lawc_fetch_host_rate", "The portal's rate in force, in requests a minute.", ["portal"]
)
HOST_REACHED = Gauge(
    "lawc_fetch_host_reached",
    "Requests a minute over the last hour's five-minute slots that had any; 0 without.",
    ["portal"],
)
HOST_PROBLEMS = Gauge(
    "lawc_fetch_host_problems",
    "The portal's problem answers of the last 24 hours, by kind.",
    ["portal", "kind"],
)
HOST_PAUSE = Gauge(
    "lawc_fetch_host_pause_seconds",
    "What is left of the pause a portal asked for, and when it ends. Absent without one.",
    ["portal", "until"],
)
TRIAL_RESULT = Gauge(
    "lawc_fetch_trial_result",
    "1 for three hours after a trial of a rate finished, with the message for the owner.",
    ["portal", "said"],
)


async def show_closed(sessions: async_sessionmaker[AsyncSession], hosts: Iterable[str]) -> set[str]:
    """Set `lawc_fetch_host_closed` for each of `hosts` from the table; return the closed."""
    async with sessions() as session:
        found = await session.scalars(
            select(FetchHost.host).where(FetchHost.closed_at.is_not(None))
        )
        closed = set(found)
    for host in hosts:
        HOST_CLOSED.labels(host).set(host in closed)
    return closed


async def show_pace(
    sessions: async_sessionmaker[AsyncSession], policies: dict[str, HostPolicy]
) -> None:
    """Set the other metrics of each portal from the tables."""
    async with sessions() as session:
        for line in await overview(session, policies):
            if line.policy is None:
                continue
            HOST_RATE.labels(line.host).set(rules.rate_in_force(line.row, line.policy, line.now))
            HOST_REACHED.labels(line.host).set(line.reached or 0)
            for kind, count in (await _problems(session, line)).items():
                HOST_PROBLEMS.labels(line.host, kind).set(count)
            until, left = line.row.paused_until, 0.0
            if until is not None:
                left = (until - line.now).total_seconds()
            _say(HOST_PAUSE, line.host, when(until) if until and left > 0 else None, left)
            _say(TRIAL_RESULT, line.host, await _trial_result(session, line, line.policy), 1)


def _say(gauge: Gauge, host: str, text: str | None, value: float) -> None:
    """Keep one series of the portal, with `text` as its second label, or none. The new one
    comes before the old one goes, so a scrape in between finds at least one."""
    if text is not None:
        gauge.labels(host, text).set(value)
    for sample in next(iter(gauge.collect())).samples:
        [other] = [said for name, said in sample.labels.items() if name != "portal"]
        if sample.labels["portal"] == host and other != text:
            gauge.remove(host, other)


async def _problems(session: AsyncSession, line: HostRate) -> Mapping[str, int]:
    row = (
        await session.execute(
            select(*(func.sum(getattr(FetchSlot, kind)).label(kind) for kind in _KINDS)).where(
                FetchSlot.host == line.host,
                FetchSlot.started_at > line.now - timedelta(days=1),
            )
        )
    ).one()
    return {kind: int(getattr(row, kind) or 0) for kind in _KINDS}


async def _trial_result(session: AsyncSession, line: HostRate, policy: HostPolicy) -> str | None:
    """The message about a trial that finished lately, while no new rate was set since."""
    event = line.last
    if event is None or not RESULT_SETTLES <= line.now - event.at < RESULT_SHOWN:
        return None
    if event.kind is FetchHostEventKind.TRIAL_HELD:
        before, tried = event.old_rate, event.new_rate
    elif event.kind is FetchHostEventKind.TRIAL_ENDED:
        tried, before = event.old_rate, event.new_rate
    else:
        return None
    if before is None or tried is None:
        return None
    times = await _times(session, event, tried)
    if event.kind is FetchHostEventKind.TRIAL_ENDED:
        cause = event.why if len(event.why) <= CAUSE_LIMIT else f"{event.why[:CAUSE_LIMIT]}…"
        return (
            f"the trial at {tried} a minute ended, and the rate is back to {before}. {times} "
            f"`lawc rates show {line.host}` gives the record. The cause: {cause}"
        )
    following = rules.next_step(tried, policy)
    if following <= tried:
        step = f"This is its ceiling: a rate above {tried} takes a pull request."
    else:
        command = f"lawc rates set {line.host} {following} --by WHO --why WHY"
        step = f"The next step, if you want it: `{command}`"
    return f"the trial at {tried} a minute held. {times} {step}"


async def _times(session: AsyncSession, event: FetchHostEvent, tried: int) -> str:
    """The answer times at the rate in use before the trial, and at the rate it tried."""
    start = await session.scalar(
        select(FetchHostEvent)
        .where(
            FetchHostEvent.host == event.host,
            FetchHostEvent.kind == FetchHostEventKind.SET,
            FetchHostEvent.new_rate == tried,
            FetchHostEvent.id < event.id,
        )
        .order_by(FetchHostEvent.id.desc())
        .limit(1)
    )
    if start is None or start.old_rate is None:
        return "Its start is not in the record, so there are no answer times to compare."
    before, started, end = start.old_rate, start.at, event.at
    if event.kind is FetchHostEventKind.TRIAL_HELD:
        end -= rules.SLOT  # the rate stays, so the slot in which it held goes on filling
    # The slot in which the trial began has the old rate's answers under the old rate.
    old = await by_rate(
        session,
        event.host,
        FetchSlot.rate_per_minute == before,
        FetchSlot.started_at.between(started - COMPARED_WITH, started),
    )
    new = await by_rate(
        session,
        event.host,
        FetchSlot.rate_per_minute == tried,
        FetchSlot.started_at.between(started - rules.SLOT, end),
    )
    first, second = (found[0] if found else AtRate(0, 0, 0) for found in (old, new))
    half, most = ((first.within(share), second.within(share)) for share in (0.5, 0.95))
    if not first.first_byte:
        return (
            f"Answer times: half within {half[1]} and 95% within {most[1]} during the trial, "
            f"none recorded at {before} before it."
        )
    return (
        f"Answer times: half within {half[0]} before and {half[1]} during, "
        f"95% within {most[0]} before and {most[1]} during."
    )

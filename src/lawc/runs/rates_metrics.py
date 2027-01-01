"""What Prometheus sees of each portal's pace, read from the tables by the worker.

A backfill container is not scraped, so the worker reads for everybody what the containers
wrote (docs/fetch-layer.md §6). Only the end of a portal's key comes from the settings.
Grafana's alerts take their texts from three of the metrics:
the words are made here, where a test can read them.
"""

import logging
from collections.abc import Iterable, Mapping
from datetime import datetime, time, timedelta

from prometheus_client import Gauge
from sqlalchemy import Date, case, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.config import Settings
from lawc.db.models.fetch import (
    FetchHost,
    FetchHostEvent,
    FetchHostEventKind,
    FetchIssue,
    FetchSlot,
)
from lawc.fetch import FetchOutcome, HostPolicy, rules
from lawc.fetch.errors import PortalKeyError
from lawc.fetch.keys import portal_key
from lawc.runs.rates import AMSTERDAM, AtRate, HostRate, by_rate, overview, when

log = logging.getLogger("lawc.runs.rates_metrics")

LONG_PAUSE_SECONDS = 3600
"""A run waits this long for a portal (`RUN_PATIENCE`): the alert "long pause" starts here."""
RESULT_SHOWN = timedelta(hours=3)
"""Long enough for a deploy in between, and shorter than Grafana's first reminder."""
RESULT_SETTLES = rules.SLOT + timedelta(minutes=1)
"""The slot in which a trial finished goes on filling with late answers. The message is a label,
so one that changed would arrive as a second message."""
COMPARED_WITH = timedelta(days=30)
CAUSE_LIMIT = 200
PROBLEM_DAYS = 7
_KINDS = ("server_error", "no_answer", "told_to_wait", "refused", "other")

PORTALS_READ = Gauge(
    "lawc_fetch_portals_read_timestamp_seconds",
    "When the worker last read the portals from the tables: which are closed, and their pace. "
    "0 until its first reading.",
    ["what"],
)
HOST_CLOSED = Gauge(
    "lawc_fetch_host_closed",
    "1 while no request may go to the portal (fetch_host.closed_at), else 0.",
    ["portal"],
)
HOST_RATE = Gauge(
    "lawc_fetch_host_rate",
    "The rate set for the portal, in requests a minute. While it is slowed, it is asked at less.",
    ["portal"],
)
HOST_REACHED = Gauge(
    "lawc_fetch_host_reached",
    "Requests a minute over the last 24 hours' five-minute slots that had any; 0 without.",
    ["portal"],
)
HOST_CEILING = Gauge(
    "lawc_fetch_host_ceiling",
    "The highest rate the owner can set (ceiling_per_minute in source.toml).",
    ["portal"],
)
HOST_STATE = Gauge(
    "lawc_fetch_host_state",
    "1 for what the portal's pace is now: normal, trial, slowed, paused or closed.",
    ["portal", "state"],
)
HOST_PROBLEMS = Gauge(
    "lawc_fetch_host_problems",
    "The portal's problem answers of each of the last seven days in Amsterdam, by kind.",
    ["portal", "kind", "day"],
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
KEY_END = Gauge(
    "lawc_fetch_key_end_timestamp_seconds",
    "When the key for the portal ends, as the key itself says, and the same in words. Read when "
    "the worker starts. Absent without a key, or for a key that does not say.",
    ["portal", "setting", "ends"],
)


def show_key_ends(policies: Mapping[str, HostPolicy], settings: Settings) -> None:
    """Set `lawc_fetch_key_end_timestamp_seconds` for each portal that asks for a key. Without a
    usable key only that portal's source fails, so here it is a line in the log."""
    for host, policy in policies.items():
        if policy.bearer_setting is None:
            continue
        try:
            key = portal_key(host, policy.bearer_setting, settings)
        except PortalKeyError as error:
            log.warning("%s", error, extra={"host": host})
            continue
        if (ends := key.ends) is None:
            log.info(
                "the key in %s does not say when it ends, so no alert comes before its end",
                key.setting,
                extra={"host": host},
            )
            continue
        words = f"{ends.astimezone(AMSTERDAM):%-d %b %Y %H:%M %Z}"
        KEY_END.labels(host, key.setting, words).set(ends.timestamp())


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
            HOST_RATE.labels(line.host).set(rules.set_or_start_rate(line.row, line.policy))
            HOST_REACHED.labels(line.host).set(line.reached or 0)
            HOST_CEILING.labels(line.host).set(line.policy.ceiling)
            _say(HOST_STATE, line.host, _state(line), 1)
            _show_problems(line.host, await _problems(session, line))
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


def _state(line: HostRate) -> str:
    """In a few words what `lawc rates` says in full. What holds the portal back most wins."""
    row = line.row
    if row.closed_at is not None:
        return "closed"
    if row.paused_until is not None and row.paused_until > line.now:
        return f"paused until {when(row.paused_until)}"
    if row.slow_until is not None and rules.is_slow(row, line.now):
        return f"{rules.speed(row)} until {when(row.slow_until)}"
    return "normal" if row.trial_since is None else "trial"


async def _problems(session: AsyncSession, line: HostRate) -> Mapping[tuple[str, str], int]:
    """The problems per kind and day, with a 0 for a day without: a graph needs every day.
    Each counts once, unlike in `fetch_slot`, where a 503 that asks for a pause is two signs."""
    today = line.now.astimezone(AMSTERDAM).date()
    days = [today - timedelta(days=ago) for ago in range(PROBLEM_DAYS)]
    counts = {(kind, day.isoformat()): 0 for day in days for kind in _KINDS}
    status = FetchIssue.status
    kind = case(
        (FetchIssue.outcome == FetchOutcome.BLOCKED, "refused"),
        (status.is_(None), "no_answer"),
        (status == 429, "told_to_wait"),
        (status >= 500, "server_error"),
        else_="other",
    )
    for row in await session.execute(
        select(
            kind.label("kind"),
            cast(func.timezone(AMSTERDAM.key, FetchIssue.at), Date).label("day"),
            func.count().label("problems"),
        )
        .where(
            FetchIssue.host == line.host,
            FetchIssue.at >= datetime.combine(days[-1], time(), AMSTERDAM),
        )
        .group_by("kind", "day")
    ):
        counts[row.kind, row.day.isoformat()] = row.problems
    return counts


def _show_problems(host: str, counts: Mapping[tuple[str, str], int]) -> None:
    for (kind, day), count in counts.items():
        HOST_PROBLEMS.labels(host, kind, day).set(count)
    for sample in next(iter(HOST_PROBLEMS.collect())).samples:
        kind, day = sample.labels["kind"], sample.labels["day"]
        if sample.labels["portal"] == host and (kind, day) not in counts:
            HOST_PROBLEMS.remove(host, kind, day)


async def _trial_result(session: AsyncSession, line: HostRate, policy: HostPolicy) -> str | None:
    """The message about a trial that finished lately, while no new rate was set since. A closed
    portal has none: its own alert speaks, and no rate is in use."""
    event = line.last
    if line.row.closed_at is not None:
        return None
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

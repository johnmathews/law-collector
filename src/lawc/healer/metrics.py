"""What Grafana sees of the repair agent, read from the tables by the worker (W69).

Every 30 seconds the worker reads the money of the month, the money of each month and the
newest 10 sessions, so a restart loses nothing (docs/health.md §7.3). The money is the sum
the cap is checked against (`lawc.healer.budget.month_money`).

No label holds a text of a session. A panel turns `outcome` into a sign and words.
"""

import logging
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import defer

from lawc.config import Settings
from lawc.db.models.healer import (
    AgentSession,
    AgentSessionStatus,
    Incident,
    IncidentState,
    SessionEnd,
)
from lawc.healer.budget import AgentBudget, month_money, month_start
from lawc.healer.sandbox import gate_answers
from lawc.runs.source_metrics import Metrics, Sample, SourceFigures

log = logging.getLogger(__name__)

RECENT_SESSIONS = 10
MONTHS = 12

STATES = ("off", "ready", "working", "spent")
"""What the agent is doing now: switched off, ready, in a session, or out of money."""

NO_GATE = "no gate"
"""Switched on, but the agent gate does not answer, so no session can start. The dashboard has no
words of its own for this one: it shows the name as it is."""

# The codes a panel turns into words (docs/health.md §7.3 has the table; a test compares).
OUTCOME_CODES = {
    "fix proposed": 1,
    "part of a fix": 2,
    "no fix": 3,
    "out of time": 4,
    "failed": 5,
    "worker stopped": 6,
    "refused": 7,
    "working": 8,
    "no outcome": 9,  # it finished; its patch is being checked, or that was cut off
    "report, no fix": 10,  # `lawc agent show` prints the report
}

ONLY_A_REPORT = and_(
    AgentSession.proposal["report"].is_not(None), AgentSession.proposal["diff"].is_(None)
)
"""Whether a session left a report without a patch (`report_findings`), for a query that leaves
the report itself in the database."""

READ_AT = "lawc_healer_read_timestamp_seconds"
READ: Metrics = {
    READ_AT: ("When the worker last read the repair agent's tables. 0 until it did.", ()),
    "lawc_healer_state": (
        "1 for what the repair agent is doing now: off, ready, working, spent (no session "
        "fits in this month's money any more), or no gate (the agent gate does not answer).",
        ("state",),
    ),
    "lawc_healer_month_usd": (
        "This UTC month's money in US dollars: spent by settled sessions, held by a running "
        "one, left of the cap, and the cap.",
        ("figure",),
    ),
    "lawc_healer_half_spent_timestamp_seconds": (
        "When the settled sessions of this UTC month reached half of the cap. Absent until then.",
        (),
    ),
    "lawc_healer_sessions": (
        "Sessions started in each UTC month, refused ones aside, from the month of the first "
        "session, at most 12 months.",
        ("month",),
    ),
    "lawc_healer_spent_usd": (
        "What the settled sessions of each UTC month cost. A month without one is absent, not 0.",
        ("month",),
    ),
    "lawc_healer_recent_id": (
        "The number of each of the newest 10 sessions, 01 the newest.",
        ("nth", "source", "incident"),
    ),
    "lawc_healer_recent": (
        "The newest 10 sessions, 01 the newest: started, seconds, attempt, outcome (a code), "
        "steps, tokens, spent_usd, pull_request. What is not known is absent.",
        ("nth", "figure"),
    ),
}
AGENT = SourceFigures(metrics=READ, read_at=READ_AT)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def stale_after(settings: Settings) -> timedelta:
    """How long after its start a session without an end counts as lost."""
    return timedelta(seconds=2 * settings.healer_session_timeout_seconds)


def outcome_of(
    row: AgentSession, now: datetime, stale: timedelta, *, only_a_report: bool | None
) -> str:
    """What came of a session, as one of `OUTCOME_CODES`. `only_a_report`: `ONLY_A_REPORT` of
    its row."""
    if row.status is AgentSessionStatus.REFUSED:
        return "refused"
    if row.outcome is IncidentState.FIX_PROPOSED:
        return "fix proposed"
    if row.outcome is IncidentState.PARTLY_HEALED:
        return "part of a fix"
    if only_a_report and row.outcome is not None:
        return "report, no fix"  # also of a session that ran out of time after it
    if row.ended is SessionEnd.TIMEOUT:
        return "out of time"
    if row.ended is SessionEnd.STOPPED:
        return "worker stopped"
    if row.status is AgentSessionStatus.FAILED:
        return "failed"
    if row.outcome is not None:
        return "no fix"
    if row.ended is not None:
        return "no outcome"
    # It runs. When it does not end, its worker is gone.
    return "working" if now - row.started_at <= stale else "worker stopped"


def tokens_of(row: AgentSession) -> int | None:
    """Every token of a session, read, written and cached; None when they are not known."""
    counts = (row.input_tokens, row.output_tokens, row.cache_read_tokens, row.cache_write_tokens)
    known = [count for count in counts if count is not None]
    return sum(known) if known else None


def _figures(
    row: AgentSession, now: datetime, stale: timedelta, only_a_report: bool | None
) -> Iterator[tuple[str, float]]:
    outcome = outcome_of(row, now, stale, only_a_report=only_a_report)
    yield "started", row.started_at.timestamp()
    yield "outcome", OUTCOME_CODES[outcome]
    if outcome not in {"refused", "worker stopped"}:
        yield "seconds", ((row.finished_at or now) - row.started_at).total_seconds()
    if outcome != "refused":
        yield "steps", row.steps + row.steps_missing
    tokens = tokens_of(row)
    for name, value in (
        ("attempt", row.attempt),
        ("tokens", tokens),
        ("spent_usd", row.spent_usd),
        ("pull_request", row.pr_number),
    ):
        if value is not None:
            yield name, float(value)


def _months(first: date, last: date) -> Iterator[date]:
    month = last
    for _ in range(MONTHS):
        if month < first:
            return
        yield month
        month = (month - timedelta(days=1)).replace(day=1)


async def _half_spent_at(session: AsyncSession, month: date, cap: Decimal) -> datetime | None:
    """When the money spent this month reached half of the cap: a fact of the tables, so a
    restart or a gap in the readings does not move it, and the alert on it comes once."""
    so_far = (
        select(
            AgentSession.finished_at.label("at"),
            func.sum(AgentSession.spent_usd)
            .over(order_by=(AgentSession.finished_at, AgentSession.id))
            .label("spent"),
        )
        .where(AgentSession.month == month, AgentSession.spent_usd.is_not(None))
        .subquery()
    )
    found: datetime | None = await session.scalar(
        select(func.min(so_far.c.at)).where(so_far.c.spent >= cap / 2)
    )
    return found


_gate_was_away = False


def _say_if_the_gate_is_away(state: str) -> None:
    """In the log once, when it goes and when it is back: the figures are read every 30 s."""
    global _gate_was_away
    away = state == NO_GATE
    if away and not _gate_was_away:
        log.warning("the agent gate does not answer: no repair session can start")
    elif _gate_was_away and state == "ready":
        log.info("the agent gate answers again")
    if away or state in {"ready", "off"}:
        _gate_was_away = away


async def show_agent(
    sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    figures: SourceFigures = AGENT,
    clock: Callable[[], datetime] = _utcnow,
) -> None:
    """Settle what a dead worker left running, then read every figure and show them together."""
    budget = AgentBudget.from_settings(settings, sessions, clock=clock)
    exhausted = await budget.refresh()
    now = clock()
    month, stale = month_start(now), stale_after(settings)
    async with sessions() as session:
        # One moment for all of them, so the month and its sessions agree.
        await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        money = await month_money(session, month)
        started = AgentSession.status != AgentSessionStatus.REFUSED
        per_month = {
            when: (spent, count)
            for when, spent, count in await session.execute(
                select(
                    AgentSession.month,
                    func.sum(AgentSession.spent_usd),
                    func.count(),
                )
                .where(started)
                .group_by(AgentSession.month)
            )
        }
        rows = (
            await session.execute(
                select(AgentSession, Incident.key, ONLY_A_REPORT)
                .outerjoin(Incident, Incident.id == AgentSession.incident_id)
                .options(defer(AgentSession.proposal), defer(AgentSession.replay))
                .order_by(AgentSession.id.desc())
                .limit(RECENT_SESSIONS)
            )
        ).all()
        half = await _half_spent_at(session, month, budget.monthly_cap_usd)
        healing = await session.scalar(
            select(func.count()).where(Incident.state == IncidentState.INVESTIGATING)
        )
    state = "ready"
    if not settings.healer_enabled:
        state = "off"
    elif money.held_usd or healing:
        state = "working"
    elif exhausted:
        state = "spent"
    elif not await gate_answers(Path(settings.healer_gate_socket)):
        state = NO_GATE
    _say_if_the_gate_is_away(state)
    cap = budget.monthly_cap_usd
    samples: list[Sample] = [("lawc_healer_state", (state,), 1)]
    for figure, amount in (
        ("spent", money.spent_usd),
        ("held", money.held_usd),
        ("left", max(cap - money.total, Decimal(0))),
        ("cap", cap),
    ):
        samples.append(("lawc_healer_month_usd", (figure,), float(amount)))
    if half is not None:
        samples.append(("lawc_healer_half_spent_timestamp_seconds", (), half.timestamp()))
    if per_month:
        for when in _months(min(per_month), month):
            spent, count = per_month.get(when, (None, 0))
            samples.append(("lawc_healer_sessions", (f"{when:%Y-%m}",), count))
            if spent is not None:
                samples.append(("lawc_healer_spent_usd", (f"{when:%Y-%m}",), float(spent)))
    for place, (row, incident, only_a_report) in enumerate(rows, start=1):
        nth = f"{place:02}"
        samples.append(("lawc_healer_recent_id", (nth, row.source_key, incident or "none"), row.id))
        samples += [
            ("lawc_healer_recent", (nth, figure), value)
            for figure, value in _figures(row, now, stale, only_a_report)
        ]
    figures.show(samples, now.timestamp())

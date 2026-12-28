"""What the owner sees and changes of each portal's pace (`lawc rates`).

The rules are in `lawc.fetch.rules`; this module applies them to the host's locked row and
writes the event. The hosts and their ceilings come from the registered sources.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta

from prometheus_client import Gauge
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.collectors.registry import RegisteredSource
from lawc.db.models.fetch import FetchHost, FetchHostEvent, FetchHostEventKind, FetchSlot
from lawc.fetch import HostPolicy, rules
from lawc.fetch.rules import Change, RateRefusedError
from lawc.fetch.shared import clean, full_slots, locked_host, record_changes

REACHED_OVER = timedelta(hours=1)
HOST_CLOSED = Gauge(
    "lawc_fetch_host_closed",
    "1 while no request may go to the portal (fetch_host.closed_at), else 0.",
    ["host"],
)
_OUTCOMES = (
    FetchHostEventKind.SET,
    FetchHostEventKind.OPENED,
    FetchHostEventKind.TRIAL_HELD,
    FetchHostEventKind.TRIAL_ENDED,
)


def policies_by_host(sources: Iterable[RegisteredSource]) -> dict[str, HostPolicy]:
    """Every host some source asks. Sources that share one agree about it (a test checks)."""
    policies: dict[str, HostPolicy] = {}
    for source in sources:
        for host, policy in source.config.host_policies().items():
            policies.setdefault(host.lower(), policy)
    return dict(sorted(policies.items()))


@dataclass(frozen=True, slots=True)
class HostRate:
    """One line of `lawc rates`. `policy` is None for a host no source asks any more."""

    host: str
    policy: HostPolicy | None
    row: FetchHost
    now: datetime
    reached: float | None
    """Requests a minute over the last hour's five-minute slots that had any."""
    trial_hours: float
    last: FetchHostEvent | None
    """The last time a rate was set or a trial finished."""


async def overview(session: AsyncSession, policies: dict[str, HostPolicy]) -> list[HostRate]:
    now = await _now(session)
    rows = {row.host: row for row in await session.scalars(select(FetchHost))}
    lines = []
    for host in [*policies, *sorted(rows.keys() - policies.keys())]:
        row, policy = rows.get(host) or FetchHost(host=host), policies.get(host)
        full = 0 if policy is None else await full_slots(session, row, policy)
        last = await session.scalar(
            select(FetchHostEvent)
            .where(FetchHostEvent.host == host, FetchHostEvent.kind.in_(_OUTCOMES))
            .order_by(FetchHostEvent.id.desc())
            .limit(1)
        )
        lines.append(
            HostRate(
                host=host,
                policy=policy,
                row=row,
                now=now,
                reached=await _reached(session, host, now),
                trial_hours=full * rules.SLOT / timedelta(hours=1),
                last=last,
            )
        )
    return lines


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


async def _reached(session: AsyncSession, host: str, now: datetime) -> float | None:
    """The slot in progress is left out: it would always look slow."""
    requests, slots = (
        await session.execute(
            select(func.sum(FetchSlot.requests), func.count(FetchSlot.started_at.distinct())).where(
                FetchSlot.host == host,
                FetchSlot.started_at > now - REACHED_OVER,
                FetchSlot.started_at <= now - rules.SLOT,
            )
        )
    ).one()
    return float(requests) / (slots * (rules.SLOT / timedelta(minutes=1))) if slots else None


async def set_rate(
    session: AsyncSession, host: str, policy: HostPolicy, rate: int, *, by: str, why: str
) -> FetchHost:
    row, now = await locked_host(session, host), await _now(session)
    _record(session, row, now, by, why, rules.set_rate(row, policy, now, rate))
    return row


async def close(
    session: AsyncSession, host: str, policy: HostPolicy, *, by: str, why: str
) -> FetchHost:
    row, now = await locked_host(session, host), await _now(session)
    changes = rules.close(row, policy, now, clean(by), clean(why))
    if not changes:
        msg = f"{host} is already closed: {row.closed_reason} (by {row.closed_by})"
        raise RateRefusedError(msg)
    _record(session, row, now, by, why, changes)
    return row


async def reopen(
    session: AsyncSession, host: str, policy: HostPolicy, rate: int, *, by: str, why: str
) -> FetchHost:
    row, now = await locked_host(session, host), await _now(session)
    _record(session, row, now, by, why, rules.reopen(row, policy, now, rate))
    return row


async def resume(
    session: AsyncSession, host: str, policy: HostPolicy, *, by: str, why: str
) -> FetchHost:
    """End a pause that the portal asked for. Only `lawc rates resume` does this."""
    row, now = await locked_host(session, host), await _now(session)
    _record(session, row, now, by, why, rules.resume(row, policy, now))
    return row


async def note(session: AsyncSession, host: str, *, by: str, why: str) -> None:
    """Write something down about a portal, such as an answer from its owner."""
    session.add(
        FetchHostEvent(
            host=host,
            at=await _now(session),
            kind=FetchHostEventKind.NOTE,
            who=clean(by),
            why=clean(why),
        )
    )


def _record(
    session: AsyncSession, row: FetchHost, now: datetime, by: str, why: str, changes: list[Change]
) -> None:
    said = [Change(c.kind, c.old_rate, c.new_rate, clean(why)) for c in changes]
    record_changes(session, row.host, now, clean(by), said)


async def _now(session: AsyncSession) -> datetime:
    """Postgres's time, which decides about turns, pauses and trials."""
    now: datetime = (await session.execute(select(func.clock_timestamp()))).scalar_one()
    return now

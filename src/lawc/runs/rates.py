"""What the owner sees and changes of each portal's pace (`lawc rates`).

The rules are in `lawc.fetch.rules`; this module applies them to the host's locked row and
writes the event. The hosts and their ceilings come from the registered sources.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import BigInteger, ColumnElement, cast, func, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.collectors.registry import RegisteredSource
from lawc.db.models.fetch import (
    FetchHost,
    FetchHostEvent,
    FetchHostEventKind,
    FetchIssue,
    FetchSlot,
)
from lawc.fetch import HostPolicy, rules
from lawc.fetch.rules import Change, RateRefusedError
from lawc.fetch.shared import (
    FIRST_BYTE_BUCKETS,
    clean,
    full_slots,
    locked_host,
    record_changes,
)

AMSTERDAM = ZoneInfo("Europe/Amsterdam")
REACHED_OVER = timedelta(hours=24)
REASON_KEPT = 200
_OUTCOMES = (
    FetchHostEventKind.SET,
    FetchHostEventKind.OPENED,
    FetchHostEventKind.TRIAL_HELD,
    FetchHostEventKind.TRIAL_ENDED,
)


def when(moment: datetime) -> str:
    """A time as the owner reads it: Amsterdam's, with its zone."""
    return f"{moment.astimezone(AMSTERDAM):%-d %b %H:%M %Z}"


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
    """Requests a minute over the last 24 hours' five-minute slots that had any."""
    trial_hours: float
    last: FetchHostEvent | None
    """The last time a rate was set or a trial finished."""


@dataclass(frozen=True, slots=True)
class AtRate:
    """What a portal answered while it was asked at one rate."""

    rate: int
    slots: int
    """The five-minute slots with at least one request."""
    requests: int
    server_errors: int = 0
    no_answer: int = 0
    pauses: int = 0
    refusals: int = 0
    first_byte: Mapping[str, int] = field(default_factory=dict)
    """Answers per bucket of the time to their first byte (`FetchSlot.first_byte`)."""

    @property
    def hours(self) -> float:
        return self.slots * rules.SLOT / timedelta(hours=1)

    @property
    def reached(self) -> float:
        return self.requests / (self.slots * (rules.SLOT / timedelta(minutes=1)))

    def within(self, share: float) -> str:
        """The time within which this share of the answers began, as the bucket's bound."""
        needed = share * sum(self.first_byte.values())
        if not needed:
            return "-"
        counted = 0
        for bound in FIRST_BYTE_BUCKETS:
            counted += self.first_byte.get(f"{bound:g}", 0)
            if counted >= needed:
                return f"{bound:g} s"
        return f"over {FIRST_BYTE_BUCKETS[-1]:g} s"


@dataclass(frozen=True, slots=True)
class HostRecord:
    """Everything `lawc rates show` prints. `issues` and `events` are the newest ones."""

    line: HostRate
    rates: Sequence[AtRate]
    issues: Sequence[FetchIssue]
    issue_count: int
    events: Sequence[FetchHostEvent]
    event_count: int

    @property
    def empty(self) -> bool:
        return not (self.rates or self.issue_count or self.event_count)


async def overview(session: AsyncSession, policies: dict[str, HostPolicy]) -> list[HostRate]:
    rows = {row.host: row for row in await session.scalars(select(FetchHost))}
    return [
        await _host_rate(session, rows.get(host) or FetchHost(host=host), policies.get(host))
        for host in [*policies, *sorted(rows.keys() - policies.keys())]
    ]


async def record(
    session: AsyncSession, host: str, policy: HostPolicy | None, *, last: int
) -> HostRecord:
    """The record of one portal, with its `last` problems and changes, newest first."""
    row = await session.get(FetchHost, host) or FetchHost(host=host)
    issues = select(FetchIssue).where(FetchIssue.host == host)
    events = select(FetchHostEvent).where(FetchHostEvent.host == host)
    return HostRecord(
        line=await _host_rate(session, row, policy),
        rates=await by_rate(session, host),
        issues=list(
            await session.scalars(
                issues.order_by(FetchIssue.at.desc(), FetchIssue.id.desc()).limit(last)
            )
        ),
        issue_count=await _count(session, FetchIssue, host),
        events=list(
            await session.scalars(
                events.order_by(FetchHostEvent.at.desc(), FetchHostEvent.id.desc()).limit(last)
            )
        ),
        event_count=await _count(session, FetchHostEvent, host),
    )


async def _count(session: AsyncSession, table: type[FetchIssue | FetchHostEvent], host: str) -> int:
    counted = await session.scalar(
        select(func.count()).select_from(table).where(table.host == host)
    )
    return counted or 0


async def by_rate(session: AsyncSession, host: str, *where: ColumnElement[bool]) -> list[AtRate]:
    """What the portal answered at each rate, over the slots that `where` keeps."""
    bucket = func.jsonb_each_text(FetchSlot.first_byte).table_valued("key", "value").lateral()
    times: dict[int, dict[str, int]] = {}
    for rate, key, answers in await session.execute(
        select(FetchSlot.rate_per_minute, bucket.c.key, func.sum(cast(bucket.c.value, BigInteger)))
        .select_from(FetchSlot)
        .join(bucket, true())
        .where(FetchSlot.host == host, *where)
        .group_by(FetchSlot.rate_per_minute, bucket.c.key)
    ):
        times.setdefault(rate, {})[key] = int(answers)
    totals = await session.execute(
        select(
            FetchSlot.rate_per_minute.label("rate"),
            func.count().label("slots"),
            *(
                func.sum(column).label(column.key)
                for column in (
                    FetchSlot.requests,
                    FetchSlot.server_errors,
                    FetchSlot.no_answer,
                    FetchSlot.pauses,
                    FetchSlot.refusals,
                )
            ),
        )
        .where(FetchSlot.host == host, *where)
        .group_by(FetchSlot.rate_per_minute)
        .order_by(FetchSlot.rate_per_minute)
    )
    return [
        AtRate(
            rate=total.rate,
            slots=total.slots,
            requests=int(total.requests),
            server_errors=int(total.server_errors),
            no_answer=int(total.no_answer),
            pauses=int(total.pauses),
            refusals=int(total.refusals),
            first_byte=times.get(total.rate, {}),
        )
        for total in totals
    ]


async def _host_rate(session: AsyncSession, row: FetchHost, policy: HostPolicy | None) -> HostRate:
    now = await _now(session)
    full = 0 if policy is None else await full_slots(session, row, policy)
    last = await session.scalar(
        select(FetchHostEvent)
        .where(FetchHostEvent.host == row.host, FetchHostEvent.kind.in_(_OUTCOMES))
        .order_by(FetchHostEvent.id.desc())
        .limit(1)
    )
    return HostRate(
        host=row.host,
        policy=policy,
        row=row,
        now=now,
        reached=await _reached(session, row.host, now),
        trial_hours=full * rules.SLOT / timedelta(hours=1),
        last=last,
    )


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
    session: AsyncSession,
    host: str,
    policy: HostPolicy,
    seen: datetime | None,
    *,
    by: str,
    why: str,
) -> FetchHost:
    """End a pause that the portal asked for, unless it got longer than `seen`. Only
    `lawc rates resume` does this. The record says first what was ended, and cuts the
    portal's reason, so that neither side's words push out the other's."""
    row, now = await locked_host(session, host), await _now(session)
    until, asked = row.paused_until, row.pause_reason
    changes = rules.resume(row, policy, now, seen)
    if until is not None:
        why = f"(ended the pause until {when(until)}: {(asked or '')[:REASON_KEPT]}) {clean(why)}"
    _record(session, row, now, by, why, changes)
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

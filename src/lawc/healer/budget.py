"""The repair agent's budget: a hard monthly cap, checked in Postgres before each session.

ADR-0010 caps the agent at $50 a month. Before a session starts, `AgentBudget.reserve`
takes a transaction-scoped advisory lock, adds up the month's spend (settled sessions at
what the egress proxy metered, running ones at their whole reservation) and reserves the
per-session cap. A session that would take the month past the cap is recorded as
`refused`, raises `BudgetExhaustedError` and sets the alert gauge
`lawc_healer_agent_budget_exhausted` to 1; no container starts. The per-session cap is
the estimate because the proxy enforces it (docs/repair-agent.md §4 and §7).
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Self
from uuid import uuid4

from prometheus_client import REGISTRY, CollectorRegistry, Gauge
from sqlalchemy import case, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.config import Settings
from lawc.db.models.healer import AgentSession, AgentSessionStatus

log = logging.getLogger(__name__)

# pg_advisory_xact_lock key for reservations: "lawcheal" as a big-endian integer.
_LOCK_KEY = int.from_bytes(b"lawcheal", "big")
_SETTLED = (AgentSessionStatus.FINISHED, AgentSessionStatus.FAILED)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def month_start(when: datetime) -> date:
    """The first day of the UTC month `when` falls in: the month a session counts against."""
    utc = when.astimezone(UTC)
    return date(utc.year, utc.month, 1)


class HealerMetrics:
    """The healer's metrics, registered on `registry` (the process registry by default).

    `lawc_healer_agent_budget_exhausted` is a contract (docs/health.md §7.3): a gauge with
    no labels, 1 while no further agent session can start this month, else 0.
    """

    def __init__(self, registry: CollectorRegistry = REGISTRY) -> None:
        self.registry = registry
        self.budget_exhausted = Gauge(
            "lawc_healer_agent_budget_exhausted",
            "1 when this month's agent spend has reached the cap, else 0.",
            registry=registry,
        )


# The process-wide metrics, on the default registry that /metrics serves.
HEALER_METRICS = HealerMetrics()


class BudgetExhaustedError(RuntimeError):
    """A session would take this month's agent spend past the monthly cap."""

    def __init__(
        self, *, month_spend_usd: Decimal, monthly_cap_usd: Decimal, session_cap_usd: Decimal
    ) -> None:
        self.month_spend_usd = month_spend_usd
        self.monthly_cap_usd = monthly_cap_usd
        self.session_cap_usd = session_cap_usd
        super().__init__(
            f"this month's agent spend is ${month_spend_usd} (running sessions at their "
            f"reservation); another ${session_cap_usd} session would pass the monthly cap "
            f"of ${monthly_cap_usd}"
        )


@dataclass(frozen=True)
class Reservation:
    """A running session's hold on the budget, settled by `AgentBudget.settle`."""

    session_key: str
    source_key: str
    month: date
    reserved_usd: Decimal


class AgentBudget:
    """Reserve, refuse and settle agent sessions against the monthly cap.

    `stale_after`: a session still `running` after this long is taken to have died with
    its process; the next reservation or refresh settles it as `failed` at its whole cap.
    """

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        *,
        monthly_cap_usd: Decimal,
        session_cap_usd: Decimal,
        stale_after: timedelta = timedelta(hours=1),
        metrics: HealerMetrics | None = None,
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        if session_cap_usd <= 0 or monthly_cap_usd <= 0:
            msg = "the agent's caps must be positive"
            raise ValueError(msg)
        if session_cap_usd > monthly_cap_usd:
            msg = "the session cap must not exceed the monthly cap"
            raise ValueError(msg)
        self._sessions = sessions
        self.monthly_cap_usd = monthly_cap_usd
        self.session_cap_usd = session_cap_usd
        self.stale_after = stale_after
        self._metrics = metrics or HEALER_METRICS
        self._clock = clock

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        sessions: async_sessionmaker[AsyncSession],
        *,
        metrics: HealerMetrics | None = None,
    ) -> Self:
        """The budget for `settings`; a session is stale after twice its timeout."""
        return cls(
            sessions,
            monthly_cap_usd=settings.healer_monthly_cap_usd,
            session_cap_usd=settings.healer_session_cap_usd,
            stale_after=timedelta(seconds=2 * settings.healer_session_timeout_seconds),
            metrics=metrics,
        )

    async def reserve(
        self, *, source_key: str, model: str, session_key: str | None = None
    ) -> Reservation:
        """Reserve the session cap for a new session, or refuse it.

        Raises BudgetExhaustedError, after recording the refusal and setting the gauge to
        1, when this month's spend plus the session cap would exceed the monthly cap.
        """
        now = self._clock()
        month = month_start(now)
        key = session_key or uuid4().hex
        async with self._sessions() as session, session.begin():
            await session.execute(select(func.pg_advisory_xact_lock(_LOCK_KEY)))
            await self._settle_stale(session, now)
            spend = await self._month_spend(session, month)
            refused = spend + self.session_cap_usd > self.monthly_cap_usd
            error = BudgetExhaustedError(
                month_spend_usd=spend,
                monthly_cap_usd=self.monthly_cap_usd,
                session_cap_usd=self.session_cap_usd,
            )
            session.add(
                AgentSession(
                    session_key=key,
                    source_key=source_key,
                    model=model,
                    status=AgentSessionStatus.REFUSED if refused else AgentSessionStatus.RUNNING,
                    month=month,
                    started_at=now,
                    finished_at=now if refused else None,
                    monthly_cap_usd=self.monthly_cap_usd,
                    session_cap_usd=self.session_cap_usd,
                    reserved_usd=Decimal(0) if refused else self.session_cap_usd,
                    refusal_reason=str(error) if refused else None,
                )
            )
        if refused:
            self._metrics.budget_exhausted.set(1)
            log.warning(
                "repair agent session refused: over the monthly cap",
                extra={"source": source_key, "session_key": key, "month_spend_usd": str(spend)},
            )
            raise error
        return Reservation(
            session_key=key, source_key=source_key, month=month, reserved_usd=self.session_cap_usd
        )

    async def settle(self, reservation: Reservation, *, spent_usd: Decimal, failed: bool) -> bool:
        """Replace a reservation with the metered spend. False if it was already settled."""
        status = AgentSessionStatus.FAILED if failed else AgentSessionStatus.FINISHED
        async with self._sessions() as session, session.begin():
            result = await session.execute(
                update(AgentSession)
                .where(
                    AgentSession.session_key == reservation.session_key,
                    AgentSession.status == AgentSessionStatus.RUNNING,
                )
                .values(status=status, spent_usd=spent_usd, finished_at=self._clock())
                .returning(AgentSession.id)
            )
            settled = result.first() is not None
        if not settled:
            log.warning(
                "repair agent session was already settled",
                extra={"session_key": reservation.session_key},
            )
        await self.refresh()
        return settled

    async def month_spend(self, month: date | None = None) -> Decimal:
        """A month's spend: settled sessions as metered, running ones at their reservation."""
        async with self._sessions() as session:
            return await self._month_spend(session, month or month_start(self._clock()))

    async def refresh(self) -> bool:
        """Settle stale sessions, then set the gauge from this month's settled spend.

        Returns whether the budget is exhausted: whether the settled spend plus one session
        cap exceeds the monthly cap. The worker calls it at start, so the gauge is right
        after a restart and goes back to 0 in a new month.
        """
        now = self._clock()
        async with self._sessions() as session, session.begin():
            await session.execute(select(func.pg_advisory_xact_lock(_LOCK_KEY)))
            await self._settle_stale(session, now)
            settled = await self._settled_spend(session, month_start(now))
        exhausted = settled + self.session_cap_usd > self.monthly_cap_usd
        self._metrics.budget_exhausted.set(1 if exhausted else 0)
        return exhausted

    async def _settle_stale(self, session: AsyncSession, now: datetime) -> None:
        await session.execute(
            update(AgentSession)
            .where(
                AgentSession.status == AgentSessionStatus.RUNNING,
                AgentSession.started_at < now - self.stale_after,
            )
            .values(
                status=AgentSessionStatus.FAILED,
                spent_usd=AgentSession.reserved_usd,
                finished_at=now,
            )
        )

    @staticmethod
    async def _settled_spend(session: AsyncSession, month: date) -> Decimal:
        total = await session.scalar(
            select(func.coalesce(func.sum(AgentSession.spent_usd), 0)).where(
                AgentSession.month == month, AgentSession.status.in_(_SETTLED)
            )
        )
        return Decimal(total or 0)

    @staticmethod
    async def _month_spend(session: AsyncSession, month: date) -> Decimal:
        amount = case(
            (AgentSession.status == AgentSessionStatus.RUNNING, AgentSession.reserved_usd),
            else_=AgentSession.spent_usd,
        )
        total = await session.scalar(
            select(func.coalesce(func.sum(amount), 0)).where(
                AgentSession.month == month, AgentSession.status != AgentSessionStatus.REFUSED
            )
        )
        return Decimal(total or 0)

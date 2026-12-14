"""`agent_session`: the repair agent's budget record, one row per session (W11).

A session reserves its whole per-session cap before any container starts (`running`,
`reserved_usd`), and is settled with the spend the egress proxy metered (`finished` or
`failed`, `spent_usd`). A session that would have crossed the monthly cap is recorded as
`refused` and reserves nothing. `lawc.healer.budget` writes the rows; docs/repair-agent.md
§7 explains the budget, and migration `0005` creates the table.
"""

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import CheckConstraint, Identity, Index, Numeric
from sqlalchemy.orm import Mapped, mapped_column

from lawc.db.models.base import Base, text_enum

# Dollars with six decimals: a metered request can cost a fraction of a cent.
MONEY = Numeric(12, 6)


class AgentSessionStatus(StrEnum):
    """Where a session's money stands."""

    RUNNING = "running"  # its cap is reserved
    FINISHED = "finished"  # settled with the metered spend
    FAILED = "failed"  # settled with the metered spend (or the whole cap, if unknown)
    REFUSED = "refused"  # would have crossed the monthly cap; no container started


class AgentSession(Base):
    """One repair-agent session, or one refused, and the money it reserved and spent."""

    __tablename__ = "agent_session"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    session_key: Mapped[str] = mapped_column(unique=True)
    source_key: Mapped[str]
    model: Mapped[str]
    status: Mapped[AgentSessionStatus] = mapped_column(
        text_enum(AgentSessionStatus, "status"), server_default=AgentSessionStatus.RUNNING.value
    )
    # The first day of the UTC month the session counts against.
    month: Mapped[date]
    started_at: Mapped[datetime]
    finished_at: Mapped[datetime | None]
    # The caps in force when the session was reserved.
    monthly_cap_usd: Mapped[Decimal] = mapped_column(MONEY)
    session_cap_usd: Mapped[Decimal] = mapped_column(MONEY)
    # The session cap while running; 0 for a refusal.
    reserved_usd: Mapped[Decimal] = mapped_column(MONEY)
    # The proxy's metered spend, once settled.
    spent_usd: Mapped[Decimal | None] = mapped_column(MONEY)
    refusal_reason: Mapped[str | None]

    __table_args__ = (
        CheckConstraint("session_key <> ''", name="session_key_not_empty"),
        CheckConstraint("source_key <> ''", name="source_key_not_empty"),
        CheckConstraint("model <> ''", name="model_not_empty"),
        CheckConstraint("EXTRACT(DAY FROM month) = 1", name="month_first_day"),
        CheckConstraint(
            "monthly_cap_usd > 0 AND session_cap_usd > 0 AND reserved_usd >= 0 "
            "AND (spent_usd IS NULL OR spent_usd >= 0)",
            name="money_not_negative",
        ),
        CheckConstraint("(status = 'running') = (finished_at IS NULL)", name="finished_when_done"),
        CheckConstraint(
            "finished_at IS NULL OR finished_at >= started_at", name="finished_after_started"
        ),
        CheckConstraint(
            "(status IN ('finished', 'failed')) = (spent_usd IS NOT NULL)",
            name="spent_when_settled",
        ),
        CheckConstraint(
            "(status = 'refused') = (refusal_reason IS NOT NULL)", name="reason_when_refused"
        ),
        CheckConstraint("status <> 'refused' OR reserved_usd = 0", name="refusal_reserves_nothing"),
        Index(None, "month"),
    )

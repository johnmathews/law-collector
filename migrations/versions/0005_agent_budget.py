"""The repair agent's budget record (W11).

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-14

Creates `agent_session` (lawc.db.models.healer): one row per repair-agent session, with
the caps in force, the per-session cap it reserved before it started, and the spend the
egress proxy metered once it ended; and one row per session refused because it would
have crossed the monthly cap (docs/repair-agent.md §7).

Downgrade drops the table and the month's spend record with it: the budget then starts
from nothing.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STATUSES = ("running", "finished", "failed", "refused")


def _money(name: str, *, nullable: bool = False) -> sa.Column[object]:
    return sa.Column(name, sa.Numeric(12, 6), nullable=nullable)


def upgrade() -> None:
    allowed = ", ".join(f"'{status}'" for status in STATUSES)
    op.create_table(
        "agent_session",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("session_key", sa.Text(), nullable=False),
        sa.Column("source_key", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("status", sa.String(32), server_default="running", nullable=False),
        sa.Column("month", sa.Date(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        _money("monthly_cap_usd"),
        _money("session_cap_usd"),
        _money("reserved_usd"),
        _money("spent_usd", nullable=True),
        sa.Column("refusal_reason", sa.Text(), nullable=True),
        sa.CheckConstraint(f"status IN ({allowed})", name=op.f("ck_agent_session_status")),
        sa.CheckConstraint(
            "session_key <> ''", name=op.f("ck_agent_session_session_key_not_empty")
        ),
        sa.CheckConstraint("source_key <> ''", name=op.f("ck_agent_session_source_key_not_empty")),
        sa.CheckConstraint("model <> ''", name=op.f("ck_agent_session_model_not_empty")),
        sa.CheckConstraint(
            "EXTRACT(DAY FROM month) = 1", name=op.f("ck_agent_session_month_first_day")
        ),
        sa.CheckConstraint(
            "monthly_cap_usd > 0 AND session_cap_usd > 0 AND reserved_usd >= 0 "
            "AND (spent_usd IS NULL OR spent_usd >= 0)",
            name=op.f("ck_agent_session_money_not_negative"),
        ),
        sa.CheckConstraint(
            "(status = 'running') = (finished_at IS NULL)",
            name=op.f("ck_agent_session_finished_when_done"),
        ),
        sa.CheckConstraint(
            "finished_at IS NULL OR finished_at >= started_at",
            name=op.f("ck_agent_session_finished_after_started"),
        ),
        sa.CheckConstraint(
            "(status IN ('finished', 'failed')) = (spent_usd IS NOT NULL)",
            name=op.f("ck_agent_session_spent_when_settled"),
        ),
        sa.CheckConstraint(
            "(status = 'refused') = (refusal_reason IS NOT NULL)",
            name=op.f("ck_agent_session_reason_when_refused"),
        ),
        sa.CheckConstraint(
            "status <> 'refused' OR reserved_usd = 0",
            name=op.f("ck_agent_session_refusal_reserves_nothing"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_agent_session")),
        sa.UniqueConstraint("session_key", name=op.f("uq_agent_session_session_key")),
    )
    op.create_index(op.f("ix_agent_session_month"), "agent_session", ["month"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_agent_session_month"), table_name="agent_session")
    op.drop_table("agent_session")

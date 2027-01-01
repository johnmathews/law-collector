"""What a repair session did and what came of it (W69).

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-29

`agent_session` had the money only. It gains the incident and attempt, how the session
ended, the outcome with the patch, its replay and the pull request, the tokens, and
whether the amount is the whole cap. `agent_step` holds the steps. Every new column is
NULL or 0 for the sessions from before, which say so when they are shown
(docs/repair-agent.md §7.1).

Downgrade drops the steps and the new columns; the money stays.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ENDED = "'finished', 'failed', 'timeout', 'stopped'"
OUTCOMES = "'open', 'investigating', 'fix_proposed', 'partly_healed', 'unhealed', 'healed'"
JSON = postgresql.JSONB(astext_type=sa.Text())


def _columns() -> tuple[sa.Column[object], ...]:
    return (
        sa.Column("spent_is_cap", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column("model_calls", sa.Integer(), nullable=True),
        sa.Column("input_tokens", sa.BigInteger(), nullable=True),
        sa.Column("output_tokens", sa.BigInteger(), nullable=True),
        sa.Column("cache_read_tokens", sa.BigInteger(), nullable=True),
        sa.Column("cache_write_tokens", sa.BigInteger(), nullable=True),
        sa.Column("incident_id", sa.BigInteger(), nullable=True),
        sa.Column("attempt", sa.Integer(), nullable=True),
        sa.Column("ended", sa.String(length=32), nullable=True),
        sa.Column("ended_detail", sa.Text(), nullable=True),
        sa.Column("outcome", sa.String(length=32), nullable=True),
        sa.Column("outcome_detail", sa.Text(), nullable=True),
        sa.Column("proposal", JSON, nullable=True),
        sa.Column("replay", JSON, nullable=True),
        sa.Column("pr_number", sa.Integer(), nullable=True),
        sa.Column("pr_url", sa.Text(), nullable=True),
        sa.Column("steps", sa.Integer(), server_default="0", nullable=False),
        sa.Column("steps_missing", sa.Integer(), server_default="0", nullable=False),
        sa.Column("texts_deleted_at", sa.DateTime(timezone=True), nullable=True),
    )


CHECKS = {
    "ended": f"ended IN ({ENDED})",
    "outcome": f"outcome IN ({OUTCOMES})",
    "ended_when_settled": "ended IS NULL OR status IN ('finished', 'failed')",
    "steps_not_negative": "steps >= 0 AND steps_missing >= 0",
}


def upgrade() -> None:
    for column in _columns():
        op.add_column("agent_session", column)
    for name, rule in CHECKS.items():
        op.create_check_constraint(op.f(f"ck_agent_session_{name}"), "agent_session", rule)
    op.create_foreign_key(
        op.f("fk_agent_session_incident_id"),
        "agent_session",
        "incident",
        ["incident_id"],
        ["id"],
    )
    op.create_index(op.f("ix_agent_session_incident_id"), "agent_session", ["incident_id"])
    op.create_table(
        "agent_step",
        sa.Column("session_id", sa.BigInteger(), nullable=False),
        sa.Column("nth", sa.Integer(), autoincrement=False, nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("content", JSON, nullable=False),
        sa.CheckConstraint("nth >= 1", name=op.f("ck_agent_step_nth_from_one")),
        sa.ForeignKeyConstraint(
            ["session_id"],
            ["agent_session.id"],
            name=op.f("fk_agent_step_session_id"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("session_id", "nth", name=op.f("pk_agent_step")),
    )


def downgrade() -> None:
    op.drop_table("agent_step")
    op.drop_index(op.f("ix_agent_session_incident_id"), table_name="agent_session")
    op.drop_constraint(op.f("fk_agent_session_incident_id"), "agent_session", type_="foreignkey")
    for name in CHECKS:
        op.drop_constraint(op.f(f"ck_agent_session_{name}"), "agent_session", type_="check")
    for column in reversed(_columns()):
        op.drop_column("agent_session", column.name)

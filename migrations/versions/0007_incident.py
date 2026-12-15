"""The healer's incidents (W12).

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-15

Creates `incident` (lawc.db.models.healer): one broken source being healed, opened from
a run's triage and moved through `open`, `investigating`, `fix_proposed`,
`partly_healed`, `unhealed` and `healed` by `lawc.healer.incidents`. It keeps the agent's
proposal, the host's replay of it and the pull request (docs/repair-agent.md §9). A
partial unique index allows one incident per source that is not `healed`.
`investigating_since` is when the current session started, set exactly while the
incident is `investigating`, so a session lost with its worker is found by its age.

It also widens `ck_fetch_state_last_outcome` with `no_content`: the fetch layer's outcome
for a 204 the host does not declare, such as the BWB repository root that a day without
an event file redirects to (plan §10; docs/fetch-layer.md §4).

Downgrade drops the table and the incident history with it, maps every `no_content`
fetch state to `error`, then narrows the CHECK again.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STATES = ("open", "investigating", "fix_proposed", "partly_healed", "unhealed", "healed")
FETCH_OUTCOMES = ("ok", "not_modified", "blocked", "not_found", "gone", "throttled", "error")
OUTCOME_CHECK = "ck_fetch_state_last_outcome"


def _outcome_check(outcomes: tuple[str, ...]) -> None:
    allowed = ", ".join(f"'{outcome}'" for outcome in outcomes)
    op.drop_constraint(op.f(OUTCOME_CHECK), "fetch_state", type_="check")
    op.create_check_constraint(op.f(OUTCOME_CHECK), "fetch_state", f"last_outcome IN ({allowed})")


def upgrade() -> None:
    allowed = ", ".join(f"'{state}'" for state in STATES)
    op.create_table(
        "incident",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("source_key", sa.Text(), nullable=False),
        sa.Column("state", sa.String(32), server_default="open", nullable=False),
        sa.Column("run_id", sa.BigInteger(), nullable=False),
        sa.Column("last_run_id", sa.BigInteger(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column(
            "checks",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'[]'::jsonb"),
            nullable=False,
        ),
        sa.Column("route", sa.Text(), nullable=True),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("session_key", sa.Text(), nullable=True),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column("proposal", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("replay", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("branch", sa.Text(), nullable=True),
        sa.Column("pr_number", sa.Integer(), nullable=True),
        sa.Column("pr_url", sa.Text(), nullable=True),
        sa.Column("opened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("investigating_since", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(f"state IN ({allowed})", name=op.f("ck_incident_state")),
        sa.CheckConstraint("key <> ''", name=op.f("ck_incident_key_not_empty")),
        sa.CheckConstraint("source_key <> ''", name=op.f("ck_incident_source_key_not_empty")),
        sa.CheckConstraint("attempts >= 0", name=op.f("ck_incident_attempts_not_negative")),
        sa.CheckConstraint(
            "jsonb_typeof(checks) = 'array'", name=op.f("ck_incident_checks_is_array")
        ),
        sa.CheckConstraint(
            "(state = 'healed') = (closed_at IS NOT NULL)",
            name=op.f("ck_incident_closed_when_healed"),
        ),
        sa.CheckConstraint(
            "updated_at >= opened_at", name=op.f("ck_incident_updated_after_opened")
        ),
        sa.CheckConstraint(
            "pr_number IS NULL OR branch IS NOT NULL", name=op.f("ck_incident_pr_has_branch")
        ),
        sa.CheckConstraint(
            "(state = 'investigating') = (investigating_since IS NOT NULL)",
            name=op.f("ck_incident_investigating_since_when_investigating"),
        ),
        sa.ForeignKeyConstraint(["run_id"], ["run.id"], name=op.f("fk_incident_run_id")),
        sa.ForeignKeyConstraint(["last_run_id"], ["run.id"], name=op.f("fk_incident_last_run_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_incident")),
        sa.UniqueConstraint("key", name=op.f("uq_incident_key")),
    )
    op.create_index(
        "ix_incident_source_key_active",
        "incident",
        ["source_key"],
        unique=True,
        postgresql_where=sa.text("state <> 'healed'"),
    )
    _outcome_check((*FETCH_OUTCOMES, "no_content"))


def downgrade() -> None:
    op.execute("UPDATE fetch_state SET last_outcome = 'error' WHERE last_outcome = 'no_content'")
    _outcome_check(FETCH_OUTCOMES)
    op.drop_index("ix_incident_source_key_active", table_name="incident")
    op.drop_table("incident")

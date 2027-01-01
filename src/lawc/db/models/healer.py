"""The healer's tables: `agent_session` (W11), `agent_step` (W69) and `incident` (W12).

`agent_session` is the repair agent's budget record, one row per session. A session
reserves its whole per-session cap before any container starts (`running`,
`reserved_usd`), and is settled with the spend the egress proxy metered (`finished` or
`failed`, `spent_usd`). A session that would have crossed the monthly cap is recorded as
`refused` and reserves nothing. `lawc.healer.budget` writes the rows; docs/repair-agent.md
§7 explains the budget, and migration `0005` creates the table.

Since W69 the row also says what the session was for and what came of it: the incident and
attempt, how it ended, the outcome, the patch with its replay, the pull request and the
tokens. `agent_step` holds what the agent did, step by step. The texts go after
`LAWC_HEALER_TEXT_DAYS` days, the row stays (`lawc.healer.record`, migration `0011`).

`incident` is one broken source being healed: opened from a run's triage, moved through
its states by `lawc.healer.incidents`, with the agent's proposal, the host's replay of it
and the pull request. docs/repair-agent.md §9 explains the lifecycle; migration `0007`
creates the table.
"""

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, Identity, Index, Integer, Numeric, text
from sqlalchemy.dialects.postgresql import JSONB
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


class IncidentState(StrEnum):
    """Where an incident stands; `lawc.healer.incidents.TRANSITIONS` says how it moves."""

    OPEN = "open"  # a run failed in a way the healer should look at; nothing tried yet
    INVESTIGATING = "investigating"  # an agent session is running on it
    FIX_PROPOSED = "fix_proposed"  # every fixture passes with the patch; a PR awaits review
    PARTLY_HEALED = "partly_healed"  # some fixtures pass with the patch, some still fail
    UNHEALED = "unhealed"  # the agent gave up, or could not run; a person must fix it
    HEALED = "healed"  # the source published again; closed


class SessionEnd(StrEnum):
    """How a session stopped. NULL while it runs, and for a refused one."""

    FINISHED = "finished"  # the agent ended its turn
    FAILED = "failed"  # the runner, the proxy or the channel failed
    TIMEOUT = "timeout"  # it ran past its time limit
    STOPPED = "stopped"  # the worker stopped, or died, in the middle


class AgentSession(Base):
    """One repair-agent session, or one refused: its money, and what came of it."""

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
    # The whole cap was charged because the real amount could not be read.
    spent_is_cap: Mapped[bool] = mapped_column(server_default=text("false"))
    # What the proxy counted: calls to the model, and their tokens. NULL: not known.
    model_calls: Mapped[int | None] = mapped_column(Integer)
    input_tokens: Mapped[int | None]
    output_tokens: Mapped[int | None]
    cache_read_tokens: Mapped[int | None]
    cache_write_tokens: Mapped[int | None]
    # What it was for. NULL for sessions from before migration 0011.
    incident_id: Mapped[int | None] = mapped_column(ForeignKey("incident.id"))
    attempt: Mapped[int | None] = mapped_column(Integer)
    ended: Mapped[SessionEnd | None] = mapped_column(text_enum(SessionEnd, "ended"))
    ended_detail: Mapped[str | None]
    # What came of the attempt: the state it left the incident in, and why. NULL until then.
    outcome: Mapped[IncidentState | None] = mapped_column(text_enum(IncidentState, "outcome"))
    outcome_detail: Mapped[str | None]
    proposal: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    replay: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    pr_number: Mapped[int | None] = mapped_column(Integer)
    pr_url: Mapped[str | None]
    # Steps saved in `agent_step`, and steps that were not (past a limit, or not written).
    steps: Mapped[int] = mapped_column(Integer, server_default="0")
    steps_missing: Mapped[int] = mapped_column(Integer, server_default="0")
    # When the steps, the patch and the replay were deleted for their age.
    texts_deleted_at: Mapped[datetime | None]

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
        CheckConstraint(
            "ended IS NULL OR status IN ('finished', 'failed')", name="ended_when_settled"
        ),
        CheckConstraint("steps >= 0 AND steps_missing >= 0", name="steps_not_negative"),
        Index(None, "month"),
        Index(None, "incident_id"),
    )


class AgentStep(Base):
    """One step of a session: what the agent said, a tool it used, or the answer it got."""

    __tablename__ = "agent_step"

    session_id: Mapped[int] = mapped_column(
        ForeignKey("agent_session.id", ondelete="CASCADE"), primary_key=True
    )
    nth: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    at: Mapped[datetime]
    # As the runner reported it, every text cut to 2,000 characters (`sandbox._clip`).
    content: Mapped[dict[str, Any]]

    __table_args__ = (CheckConstraint("nth >= 1", name="nth_from_one"),)


class Incident(Base):
    """One broken source being healed: at most one incident per source is not `healed`."""

    __tablename__ = "incident"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    # Names the incident outside the database: the branch is `heal/<source>/<key>`.
    key: Mapped[str] = mapped_column(unique=True)
    source_key: Mapped[str]
    state: Mapped[IncidentState] = mapped_column(
        text_enum(IncidentState, "state"), server_default=IncidentState.OPEN.value
    )
    # The run that opened it, and the latest run that failed the same way.
    run_id: Mapped[int] = mapped_column(ForeignKey("run.id"))
    last_run_id: Mapped[int] = mapped_column(ForeignKey("run.id"))
    # The opening run's verdict reason, the deciding checks and the route it collected by.
    reason: Mapped[str]
    checks: Mapped[list[str]] = mapped_column(JSONB, server_default=text("'[]'::jsonb"))
    route: Mapped[str | None]
    # Agent sessions run on it, and the latest one's key (agent_session.session_key).
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    session_key: Mapped[str | None]
    # Why it is in its state, in a sentence: the latest transition's note.
    detail: Mapped[str | None]
    # The agent's accepted proposal (diff, files, evidence report, the runner's replay)
    # and the host's own replay of the patch: [{"fixture", "ok", "detail"}].
    proposal: Mapped[dict[str, Any] | None]
    replay: Mapped[dict[str, Any] | None]
    # The pull request opened from the proposal.
    branch: Mapped[str | None]
    pr_number: Mapped[int | None] = mapped_column(Integer)
    pr_url: Mapped[str | None]
    opened_at: Mapped[datetime]
    updated_at: Mapped[datetime]
    closed_at: Mapped[datetime | None]
    # When the current session started: set while `investigating`, else NULL. A run that
    # joins the incident moves `updated_at`, never this, so a session lost with its
    # worker is found by its age (`IncidentTracker.sweep_stale`).
    investigating_since: Mapped[datetime | None]

    __table_args__ = (
        CheckConstraint("key <> ''", name="key_not_empty"),
        CheckConstraint("source_key <> ''", name="source_key_not_empty"),
        CheckConstraint("attempts >= 0", name="attempts_not_negative"),
        CheckConstraint("jsonb_typeof(checks) = 'array'", name="checks_is_array"),
        CheckConstraint("(state = 'healed') = (closed_at IS NOT NULL)", name="closed_when_healed"),
        CheckConstraint("updated_at >= opened_at", name="updated_after_opened"),
        CheckConstraint("pr_number IS NULL OR branch IS NOT NULL", name="pr_has_branch"),
        CheckConstraint(
            "(state = 'investigating') = (investigating_since IS NOT NULL)",
            name="investigating_since_when_investigating",
        ),
        # One incident per source until it heals: a second failure joins the first.
        Index(
            "ix_incident_source_key_active",
            "source_key",
            unique=True,
            postgresql_where=text("state <> 'healed'"),
        ),
    )

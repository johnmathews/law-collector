"""The shared pace of each portal and the record of its answers (W61).

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-28

Creates `fetch_host` (one row per host: the rate the owner set, the last rate that held, a
trial, a pause, closed or not), `fetch_host_event` (every change: who and why),
`fetch_slot` (the answers per host, five minutes and rate) and `fetch_issue` (each answer
that was a problem) (lawc.db.models.fetch, docs/fetch-layer.md §3).

What was known about the portals before this record goes in as events of the kind `known`,
each with its origin: a run of the production database, or a document. No rate is set, so
every host keeps the start rate of its source.toml.

Downgrade drops the four tables, with every rate that was set and the whole record.
"""

from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

EU = "publications.europa.eu"
DUTCH_DOCUMENTS = "repository.officiele-overheidspublicaties.nl"
DUTCH_SEARCH = "repository.overheid.nl"
EU_DOCUMENT = "docs/sources/eu-cellar.md section 2.1"

# (host, UTC time, rate a minute in use then, origin, what was seen)
KNOWN: tuple[tuple[str, datetime, int, str, str], ...] = (
    (
        EU,
        datetime(2026, 12, 19, 8, 48, tzinfo=UTC),
        60,
        "run 7",
        "73,538 fetches in 41 hours at up to 60 a minute, with no refusal",
    ),
    (
        EU,
        datetime(2026, 12, 19, 9, 43, tzinfo=UTC),
        60,
        "run 10",
        "a bot check after 36 fetches, 53 minutes after run 7 ended: HTTP 202 with "
        "x-amzn-waf-action: challenge. The cause is unknown",
    ),
    (
        EU,
        datetime(2026, 12, 21, 9, 45, tzinfo=UTC),
        30,
        EU_DOCUMENT,
        "half the rate after the bot check, for every run from here on. Backfills ran for "
        "days with no refusal",
    ),
    (
        EU,
        datetime(2026, 12, 26, 17, 59, tzinfo=UTC),
        30,
        "run 39",
        "HTTP 503 with Retry-After: 1800 on a search request; it ended the run",
    ),
    (
        EU,
        datetime(2026, 12, 27, 7, 39, tzinfo=UTC),
        30,
        "run 40",
        "107,711 documents in 12.4 hours, most of them reused files. All 32 download errors "
        "that can be traced were HTTP 300, which says something about the document",
    ),
    (
        EU,
        datetime(2026, 12, 28, 9, 32, tzinfo=UTC),
        40,
        "run 50",
        "four addresses answered HTTP 500 between 07:23 and 09:32 UTC, no refusal",
    ),
    (
        DUTCH_DOCUMENTS,
        datetime(2026, 12, 20, 12, 2, tzinfo=UTC),
        120,
        "run 11",
        "100,309 fetches in 14.3 hours, at the rate the settings allowed, with no refusal",
    ),
    (
        DUTCH_DOCUMENTS,
        datetime(2026, 12, 21, 3, 28, tzinfo=UTC),
        120,
        "run 12",
        "83,547 fetches in 11.8 hours, at the rate the settings allowed, with no refusal",
    ),
    (
        DUTCH_DOCUMENTS,
        datetime(2026, 12, 22, 15, 11, tzinfo=UTC),
        120,
        "run 20",
        "47,955 fetches in 6.7 hours, at the rate the settings allowed, with no refusal",
    ),
    (
        DUTCH_DOCUMENTS,
        datetime(2026, 12, 23, 14, 50, tzinfo=UTC),
        120,
        "run 25",
        "two connections timed out in 56,271 downloads, no refusal",
    ),
    (
        DUTCH_SEARCH,
        datetime(2026, 12, 23, 2, 22, tzinfo=UTC),
        60,
        "run 23",
        "a search request got no connection in time (ConnectTimeout); it ended the run",
    ),
    (
        DUTCH_SEARCH,
        datetime(2026, 12, 24, 8, 43, tzinfo=UTC),
        60,
        "run 31",
        "HTTP 504 on a search request; it ended the run",
    ),
    (
        DUTCH_SEARCH,
        datetime(2026, 12, 25, 5, 45, tzinfo=UTC),
        60,
        "run 35",
        "HTTP 500 on a search request; it ended the run",
    ),
)

EVENT_KINDS = (
    "known",
    "set",
    "trial_held",
    "trial_ended",
    "slowed",
    "paused",
    "closed",
    "opened",
    "note",
)
OUTCOMES = (
    "ok",
    "not_modified",
    "blocked",
    "not_found",
    "gone",
    "throttled",
    "no_content",
    "error",
)


def _moment(name: str) -> sa.Column[datetime]:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=True)


def _now(name: str) -> sa.Column[datetime]:
    return sa.Column(
        name, sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
    )


def _count(name: str) -> sa.Column[int]:
    return sa.Column(name, sa.BigInteger(), server_default="0", nullable=False)


def _counters(name: str) -> sa.Column[dict[str, int]]:
    return sa.Column(
        name, postgresql.JSONB(), server_default=sa.text("'{}'::jsonb"), nullable=False
    )


def _one_of(column: str, values: Sequence[str], table: str) -> sa.CheckConstraint:
    allowed = ", ".join(f"'{value}'" for value in values)
    return sa.CheckConstraint(f"{column} IN ({allowed})", name=op.f(f"ck_{table}_{column}"))


def upgrade() -> None:
    op.create_table(
        "fetch_host",
        sa.Column("host", sa.Text(), nullable=False),
        sa.Column("rate_per_minute", sa.BigInteger(), nullable=True),
        sa.Column("held_per_minute", sa.BigInteger(), nullable=True),
        _moment("trial_since"),
        _moment("changed_at"),
        _moment("slow_until"),
        _moment("paused_until"),
        sa.Column("pause_reason", sa.Text(), nullable=True),
        _moment("last_at"),
        _moment("closed_at"),
        sa.Column("closed_by", sa.Text(), nullable=True),
        sa.Column("closed_reason", sa.Text(), nullable=True),
        _moment("opened_at"),
        sa.CheckConstraint(
            "host = lower(host) AND host <> ''", name=op.f("ck_fetch_host_host_lowercase")
        ),
        sa.CheckConstraint(
            "(closed_at IS NULL) = (closed_reason IS NULL) "
            "AND (closed_at IS NULL) = (closed_by IS NULL)",
            name=op.f("ck_fetch_host_closed_says_why"),
        ),
        sa.PrimaryKeyConstraint("host", name=op.f("pk_fetch_host")),
    )
    event = op.create_table(
        "fetch_host_event",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("host", sa.Text(), nullable=False),
        _now("at"),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("old_rate", sa.BigInteger(), nullable=True),
        sa.Column("new_rate", sa.BigInteger(), nullable=True),
        sa.Column("who", sa.Text(), nullable=False),
        sa.Column("why", sa.Text(), nullable=False),
        sa.Column("origin", sa.Text(), nullable=True),
        _one_of("kind", EVENT_KINDS, "fetch_host_event"),
        sa.CheckConstraint("who <> '' AND why <> ''", name=op.f("ck_fetch_host_event_who_and_why")),
        sa.CheckConstraint(
            "(kind = 'known') = (origin IS NOT NULL)",
            name=op.f("ck_fetch_host_event_known_has_origin"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_fetch_host_event")),
    )
    op.create_index(op.f("ix_fetch_host_event_host_at"), "fetch_host_event", ["host", "at"])
    op.create_table(
        "fetch_slot",
        sa.Column("host", sa.Text(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("rate_per_minute", sa.BigInteger(), nullable=False),
        sa.Column("requests", sa.BigInteger(), nullable=False),
        _counters("statuses"),
        _count("server_errors"),
        _count("no_answer"),
        _count("refusals"),
        _count("pauses"),
        _counters("first_byte"),
        sa.CheckConstraint("requests > 0", name=op.f("ck_fetch_slot_requests_positive")),
        sa.PrimaryKeyConstraint(
            "host", "started_at", "rate_per_minute", name=op.f("pk_fetch_slot")
        ),
    )
    op.create_table(
        "fetch_issue",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("host", sa.Text(), nullable=False),
        _now("at"),
        sa.Column("run_id", sa.BigInteger(), nullable=True),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("status", sa.BigInteger(), nullable=True),
        sa.Column("outcome", sa.String(32), nullable=False),
        sa.Column("rate_per_minute", sa.BigInteger(), nullable=False),
        sa.Column("detail", sa.Text(), nullable=False),
        _one_of("outcome", OUTCOMES, "fetch_issue"),
        sa.ForeignKeyConstraint(["run_id"], ["run.id"], name=op.f("fk_fetch_issue_run_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_fetch_issue")),
    )
    op.create_index(op.f("ix_fetch_issue_host_at"), "fetch_issue", ["host", "at"])
    op.bulk_insert(
        event,
        [
            {
                "host": host,
                "at": at,
                "kind": "known",
                "new_rate": rate,
                "who": "migration 0009",
                "why": why,
                "origin": origin,
            }
            for host, at, rate, origin, why in KNOWN
        ],
    )


def downgrade() -> None:
    op.drop_table("fetch_issue")
    op.drop_table("fetch_slot")
    op.drop_table("fetch_host_event")
    op.drop_table("fetch_host")

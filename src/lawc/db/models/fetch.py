"""The pace of each portal and the record of its answers (W61).

One row of `fetch_host` per host holds the rate the owner set, the last rate that held, a
trial, a pause, and whether the host is closed. Every process takes its turn from that row
(`lawc.fetch.shared`), so all of them keep one pace. `fetch_host_event` keeps every change,
`fetch_slot` counts the answers per five minutes and rate, and `fetch_issue` keeps each
answer that was a problem.

A host is not a source: two sources can ask one host, so these rows name no source.
docs/fetch-layer.md §3 explains the pace; migration `0009` creates the tables, and `0010`
adds the event `resumed`.
"""

from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, Identity, Index, SmallInteger, func, text
from sqlalchemy.orm import Mapped, mapped_column

from lawc.db.models.base import Base, text_enum
from lawc.db.models.core import FetchOutcome


class FetchHost(Base):
    """The pace of one host. A host without a row, or without a rate, has its start rate."""

    __tablename__ = "fetch_host"

    host: Mapped[str] = mapped_column(primary_key=True)
    # What the owner set, in requests per minute. Not checked here: a value outside 1 to
    # the ceiling in source.toml counts as the start rate, whoever wrote it.
    rate_per_minute: Mapped[int | None]
    # The last rate that held; empty: the start rate.
    held_per_minute: Mapped[int | None]
    # Since when `rate_per_minute` is on trial; empty: it is not.
    trial_since: Mapped[datetime | None]
    # When the rate last changed: signs of strain count again ten minutes later.
    changed_at: Mapped[datetime | None]
    # Slower until then, at this part of the rate; empty: half.
    slow_until: Mapped[datetime | None]
    slow_percent: Mapped[int | None] = mapped_column(SmallInteger)
    # The host asked for this pause (`Retry-After`).
    paused_until: Mapped[datetime | None]
    pause_reason: Mapped[str | None]
    # When a request last went out: the turn.
    last_at: Mapped[datetime | None]
    closed_at: Mapped[datetime | None]
    closed_by: Mapped[str | None]
    closed_reason: Mapped[str | None]
    opened_at: Mapped[datetime | None]

    __table_args__ = (
        CheckConstraint("host = lower(host) AND host <> ''", name="host_lowercase"),
        CheckConstraint("slow_percent BETWEEN 1 AND 99", name="slow_percent_in_range"),
        CheckConstraint(
            "(closed_at IS NULL) = (closed_reason IS NULL) "
            "AND (closed_at IS NULL) = (closed_by IS NULL)",
            name="closed_says_why",
        ),
    )


class FetchHostEventKind(StrEnum):
    """What happened to a host's pace."""

    KNOWN = "known"  # evidence from before this record; `origin` says where it comes from
    SET = "set"  # the owner set a rate
    TRIAL_HELD = "trial_held"
    TRIAL_ENDED = "trial_ended"  # a sign of strain: back to the last rate that held
    SLOWED = "slowed"  # a sign of strain outside a trial: a lower rate
    PAUSED = "paused"  # the host asked for a pause
    RESUMED = "resumed"  # the owner ended that pause early
    CLOSED = "closed"
    OPENED = "opened"
    NOTE = "note"


class FetchHostEvent(Base):
    """One change of a host's pace, or a note: what, who and why."""

    __tablename__ = "fetch_host_event"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    host: Mapped[str]
    at: Mapped[datetime] = mapped_column(server_default=func.now())
    kind: Mapped[FetchHostEventKind] = mapped_column(text_enum(FetchHostEventKind, "kind"))
    old_rate: Mapped[int | None]
    new_rate: Mapped[int | None]
    who: Mapped[str]
    why: Mapped[str]
    origin: Mapped[str | None]

    __table_args__ = (
        CheckConstraint("who <> '' AND why <> ''", name="who_and_why"),
        CheckConstraint("(kind = 'known') = (origin IS NOT NULL)", name="known_has_origin"),
        Index(None, "host", "at"),
    )


class FetchSlot(Base):
    """The answers of one host in five minutes, at one rate, from every process."""

    __tablename__ = "fetch_slot"

    host: Mapped[str] = mapped_column(primary_key=True)
    started_at: Mapped[datetime] = mapped_column(primary_key=True)
    rate_per_minute: Mapped[int] = mapped_column(primary_key=True)
    requests: Mapped[int]
    # Answers per status code: {"200": 180, "303": 20}. Requests without an answer are in
    # `no_answer`.
    statuses: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    server_errors: Mapped[int] = mapped_column(server_default="0")
    no_answer: Mapped[int] = mapped_column(server_default="0")
    refusals: Mapped[int] = mapped_column(server_default="0")
    pauses: Mapped[int] = mapped_column(server_default="0")
    # Answers by the time to their first byte: {"0.25": 12} took at most 0.25 seconds and
    # longer than the bucket below.
    first_byte: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))

    __table_args__ = (CheckConstraint("requests > 0", name="requests_positive"),)


class FetchIssue(Base):
    """One answer that was a problem, or a request that got none."""

    __tablename__ = "fetch_issue"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    host: Mapped[str]
    at: Mapped[datetime] = mapped_column(server_default=func.now())
    run_id: Mapped[int | None] = mapped_column(ForeignKey("run.id"))
    url: Mapped[str]
    status: Mapped[int | None]
    outcome: Mapped[FetchOutcome] = mapped_column(text_enum(FetchOutcome, "outcome"))
    rate_per_minute: Mapped[int]
    # The header or error that names the problem.
    detail: Mapped[str]

    __table_args__ = (Index(None, "host", "at"),)

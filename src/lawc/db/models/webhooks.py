"""Watches and webhook deliveries (W15): who wants which change events, and each request.

- `watch`: one client subscription, owned by an API key: a URL, filters, the endpoint id
  its signatures name, the change-event id it starts after, and its fairness state (the
  lease of its one request in flight and its breaker, docs/webhooks.md §4).
- `webhook_delivery`: one change event for one watch: its `webhook-id` (`message_id`),
  the exact payload that is signed and sent, and where its retries stand. One per
  (watch, event), so a dispatcher that runs twice never doubles a delivery.
- `webhook_attempt`: one request of a delivery, for `GET /v1/watches/{id}/deliveries`.
- `webhook_dispatch_state`: the dispatcher's cursor, one row.

docs/webhooks.md explains the design; migration `0006` creates the tables.
"""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    ARRAY,
    BigInteger,
    CheckConstraint,
    ForeignKey,
    Identity,
    Index,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from lawc.db.models.base import Base, text_enum
from lawc.vocabulary import DocumentClass

ENDPOINT_ID_PATTERN = "^ep_[a-z2-7]{26}$"
MESSAGE_ID_PATTERN = "^msg_[a-z2-7]{26}$"


class WatchStatus(StrEnum):
    ACTIVE = "active"
    DISABLED = "disabled"


class DeliveryStatus(StrEnum):
    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class Watch(Base):
    """A client's subscription to change events: its URL, filters and signing identity."""

    __tablename__ = "watch"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    api_key_id: Mapped[int] = mapped_column(ForeignKey("api_key.id"), index=True)
    # Standard Webhooks' endpoint id: law-collector's, unique, fixed for the watch's life,
    # never with a `.`. It is part of every signature, so a delivery can't be replayed to
    # another watch.
    endpoint_id: Mapped[str] = mapped_column(unique=True)
    url: Mapped[str]
    description: Mapped[str | None]
    # Filters, combined with AND; NULL matches everything (the change feed's filters).
    jurisdiction: Mapped[str | None]
    source_key: Mapped[str | None]
    work_type: Mapped[str | None]
    work_class: Mapped[DocumentClass | None] = mapped_column(text_enum(DocumentClass, "work_class"))
    work_ids: Mapped[list[int] | None] = mapped_column(ARRAY(BigInteger))
    # Matching starts after this change event: the dispatcher's cursor at creation.
    starts_after_event_id: Mapped[int] = mapped_column(server_default="0")
    status: Mapped[WatchStatus] = mapped_column(
        text_enum(WatchStatus, "status"), server_default=WatchStatus.ACTIVE.value
    )
    disabled_at: Mapped[datetime | None]
    # Written for the client: shown as is by the API.
    disabled_reason: Mapped[str | None]
    last_delivered_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    deleted_at: Mapped[datetime | None]
    # One request in flight per watch (docs/webhooks.md §4): while a delivery of this watch
    # is being sent, the end of its lease; NULL or past when none is.
    sending_until: Mapped[datetime | None]
    # The breaker: failed requests since the last success, and, once there are
    # `BREAKER_THRESHOLD` of them, the end of the watch's pause.
    consecutive_failures: Mapped[int] = mapped_column(server_default="0")
    paused_until: Mapped[datetime | None]

    __table_args__ = (
        CheckConstraint(f"endpoint_id ~ '{ENDPOINT_ID_PATTERN}'", name="endpoint_id_format"),
        CheckConstraint("char_length(url) BETWEEN 1 AND 2048", name="url_length"),
        CheckConstraint(
            "work_ids IS NULL OR cardinality(work_ids) BETWEEN 1 AND 100", name="work_ids_count"
        ),
        CheckConstraint("starts_after_event_id >= 0", name="starts_after_not_negative"),
        CheckConstraint(
            "(status = 'disabled') = (disabled_at IS NOT NULL AND disabled_reason IS NOT NULL)",
            name="disabled_with_reason",
        ),
        CheckConstraint("consecutive_failures >= 0", name="consecutive_failures_not_negative"),
    )


class WebhookDelivery(Base):
    """One change event for one watch, until it is delivered or given up."""

    __tablename__ = "webhook_delivery"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    watch_id: Mapped[int] = mapped_column(ForeignKey("watch.id"))
    # The change event it carries. No foreign key: change events are append-only (a
    # trigger refuses UPDATE, DELETE and TRUNCATE), so the id always resolves, and a
    # foreign key would make Postgres refuse TRUNCATE change_event before that trigger
    # can say why.
    change_event_id: Mapped[int]
    # The `webhook-id` header, the same on every attempt: the receiver's idempotency key.
    message_id: Mapped[str] = mapped_column(unique=True)
    # The exact bytes (UTF-8) that are signed and sent, built once by the dispatcher.
    payload: Mapped[str]
    status: Mapped[DeliveryStatus] = mapped_column(
        text_enum(DeliveryStatus, "status"), server_default=DeliveryStatus.PENDING.value
    )
    attempts: Mapped[int] = mapped_column(server_default="0")
    # When the next attempt may start (no earlier than the end of its watch's pause); while
    # one is in flight, the end of its lease.
    next_attempt_at: Mapped[datetime | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    finished_at: Mapped[datetime | None]
    # Why it failed or was cancelled, written for the client.
    reason: Mapped[str | None]

    __table_args__ = (
        # One delivery per watch and event, however often the dispatcher runs.
        Index(None, "watch_id", "change_event_id", unique=True),
        Index(None, "status", "next_attempt_at"),
        # A watch's pending deliveries, oldest first: the next one to hand the watch on to.
        Index(
            "ix_webhook_delivery_pending_watch_id_id",
            "watch_id",
            "id",
            postgresql_where=text("status = 'pending'"),
        ),
        CheckConstraint(f"message_id ~ '{MESSAGE_ID_PATTERN}'", name="message_id_format"),
        CheckConstraint("attempts >= 0", name="attempts_not_negative"),
        CheckConstraint(
            "(status = 'pending') = (next_attempt_at IS NOT NULL)", name="next_attempt_when_pending"
        ),
        CheckConstraint("(status = 'pending') = (finished_at IS NULL)", name="finished_when_done"),
    )


class WebhookAttempt(Base):
    """One request of a delivery: when, the HTTP status or the error, how long it took."""

    __tablename__ = "webhook_attempt"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    delivery_id: Mapped[int] = mapped_column(ForeignKey("webhook_delivery.id"))
    number: Mapped[int]
    attempted_at: Mapped[datetime]
    # The `webhook-timestamp` header it was signed with (Unix seconds).
    webhook_timestamp: Mapped[int]
    status_code: Mapped[int | None]
    error: Mapped[str | None]
    duration_ms: Mapped[int]
    succeeded: Mapped[bool]

    __table_args__ = (
        Index(None, "delivery_id", "number", unique=True),
        CheckConstraint("number >= 1", name="number_positive"),
        CheckConstraint(
            "status_code IS NULL OR status_code BETWEEN 100 AND 599", name="status_code_range"
        ),
        CheckConstraint("duration_ms >= 0", name="duration_not_negative"),
        CheckConstraint("NOT succeeded OR status_code BETWEEN 200 AND 299", name="success_is_2xx"),
    )


class WebhookDispatchState(Base):
    """The dispatcher's cursor: the last change event it has matched to watches."""

    __tablename__ = "webhook_dispatch_state"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=False)
    last_event_id: Mapped[int] = mapped_column(server_default="0")
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        CheckConstraint("id = 1", name="one_row"),
        CheckConstraint("last_event_id >= 0", name="last_event_id_not_negative"),
    )

"""Watches and webhook deliveries (W15).

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-14

Creates `watch` (a client's subscription: URL, filters, endpoint id, status, and its
fairness state: the lease of its one request in flight and its breaker),
`webhook_delivery` (one change event for one watch: its `webhook-id`, the exact payload,
where its retries stand), `webhook_attempt` (each request) and `webhook_dispatch_state`
(the dispatcher's cursor, lawc.db.models.webhooks). The cursor row starts at the newest
change event, so existing history is never sent to a watch (docs/webhooks.md).

Downgrade drops the four tables: every watch, delivery and attempt with them.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

WATCH_STATUSES = ("active", "disabled")
DELIVERY_STATUSES = ("pending", "succeeded", "failed", "cancelled")


def _values(values: Sequence[str]) -> str:
    return ", ".join(f"'{value}'" for value in values)


def upgrade() -> None:
    op.create_table(
        "webhook_dispatch_state",
        sa.Column("id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("last_event_id", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("id = 1", name=op.f("ck_webhook_dispatch_state_one_row")),
        sa.CheckConstraint(
            "last_event_id >= 0", name=op.f("ck_webhook_dispatch_state_last_event_id_not_negative")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_webhook_dispatch_state")),
    )
    op.create_table(
        "watch",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("api_key_id", sa.BigInteger(), nullable=False),
        sa.Column("endpoint_id", sa.Text(), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("jurisdiction", sa.Text(), nullable=True),
        sa.Column("source_key", sa.Text(), nullable=True),
        sa.Column("work_type", sa.Text(), nullable=True),
        sa.Column("work_ids", sa.ARRAY(sa.BigInteger()), nullable=True),
        sa.Column("starts_after_event_id", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column(
            "status",
            sa.String(32),
            server_default="active",
            nullable=False,
        ),
        sa.Column("disabled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("disabled_reason", sa.Text(), nullable=True),
        sa.Column("last_delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sending_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("consecutive_failures", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("paused_until", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(f"status IN ({_values(WATCH_STATUSES)})", name=op.f("ck_watch_status")),
        sa.CheckConstraint(
            "consecutive_failures >= 0", name=op.f("ck_watch_consecutive_failures_not_negative")
        ),
        sa.CheckConstraint(
            "(status = 'disabled') = (disabled_at IS NOT NULL AND disabled_reason IS NOT NULL)",
            name=op.f("ck_watch_disabled_with_reason"),
        ),
        sa.CheckConstraint(
            "endpoint_id ~ '^ep_[a-z2-7]{26}$'", name=op.f("ck_watch_endpoint_id_format")
        ),
        sa.CheckConstraint("char_length(url) BETWEEN 1 AND 2048", name=op.f("ck_watch_url_length")),
        sa.CheckConstraint(
            "starts_after_event_id >= 0", name=op.f("ck_watch_starts_after_not_negative")
        ),
        sa.CheckConstraint(
            "work_ids IS NULL OR cardinality(work_ids) BETWEEN 1 AND 100",
            name=op.f("ck_watch_work_ids_count"),
        ),
        sa.ForeignKeyConstraint(["api_key_id"], ["api_key.id"], name=op.f("fk_watch_api_key_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_watch")),
        sa.UniqueConstraint("endpoint_id", name=op.f("uq_watch_endpoint_id")),
    )
    op.create_index(op.f("ix_watch_api_key_id"), "watch", ["api_key_id"], unique=False)
    op.create_table(
        "webhook_delivery",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("watch_id", sa.BigInteger(), nullable=False),
        sa.Column("change_event_id", sa.BigInteger(), nullable=False),
        sa.Column("message_id", sa.Text(), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.Column(
            "status",
            sa.String(32),
            server_default="pending",
            nullable=False,
        ),
        sa.Column("attempts", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.CheckConstraint(
            f"status IN ({_values(DELIVERY_STATUSES)})", name=op.f("ck_webhook_delivery_status")
        ),
        sa.CheckConstraint(
            "(status = 'pending') = (finished_at IS NULL)",
            name=op.f("ck_webhook_delivery_finished_when_done"),
        ),
        sa.CheckConstraint(
            "(status = 'pending') = (next_attempt_at IS NOT NULL)",
            name=op.f("ck_webhook_delivery_next_attempt_when_pending"),
        ),
        sa.CheckConstraint(
            "message_id ~ '^msg_[a-z2-7]{26}$'", name=op.f("ck_webhook_delivery_message_id_format")
        ),
        sa.CheckConstraint("attempts >= 0", name=op.f("ck_webhook_delivery_attempts_not_negative")),
        sa.ForeignKeyConstraint(
            ["watch_id"], ["watch.id"], name=op.f("fk_webhook_delivery_watch_id")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_webhook_delivery")),
        sa.UniqueConstraint("message_id", name=op.f("uq_webhook_delivery_message_id")),
    )
    op.create_index(
        op.f("ix_webhook_delivery_status_next_attempt_at"),
        "webhook_delivery",
        ["status", "next_attempt_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_webhook_delivery_watch_id_change_event_id"),
        "webhook_delivery",
        ["watch_id", "change_event_id"],
        unique=True,
    )
    op.create_index(
        op.f("ix_webhook_delivery_pending_watch_id_id"),
        "webhook_delivery",
        ["watch_id", "id"],
        unique=False,
        postgresql_where=sa.text("status = 'pending'"),
    )
    op.create_table(
        "webhook_attempt",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("delivery_id", sa.BigInteger(), nullable=False),
        sa.Column("number", sa.BigInteger(), nullable=False),
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("webhook_timestamp", sa.BigInteger(), nullable=False),
        sa.Column("status_code", sa.BigInteger(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("duration_ms", sa.BigInteger(), nullable=False),
        sa.Column("succeeded", sa.Boolean(), nullable=False),
        sa.CheckConstraint(
            "NOT succeeded OR status_code BETWEEN 200 AND 299",
            name=op.f("ck_webhook_attempt_success_is_2xx"),
        ),
        sa.CheckConstraint(
            "duration_ms >= 0", name=op.f("ck_webhook_attempt_duration_not_negative")
        ),
        sa.CheckConstraint("number >= 1", name=op.f("ck_webhook_attempt_number_positive")),
        sa.CheckConstraint(
            "status_code IS NULL OR status_code BETWEEN 100 AND 599",
            name=op.f("ck_webhook_attempt_status_code_range"),
        ),
        sa.ForeignKeyConstraint(
            ["delivery_id"], ["webhook_delivery.id"], name=op.f("fk_webhook_attempt_delivery_id")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_webhook_attempt")),
    )
    op.create_index(
        op.f("ix_webhook_attempt_delivery_id_number"),
        "webhook_attempt",
        ["delivery_id", "number"],
        unique=True,
    )
    # The dispatcher's one row, at the newest event: a new watch starts from now, and the
    # feed's history is never sent.
    op.execute(
        "INSERT INTO webhook_dispatch_state (id, last_event_id) "
        "SELECT 1, COALESCE(MAX(id), 0) FROM change_event"
    )
    # /v1/publications?date= reads expressions by publication date, in id order.
    op.create_index(
        op.f("ix_expression_published_on_id"), "expression", ["published_on", "id"], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_expression_published_on_id"), table_name="expression")
    op.drop_index(op.f("ix_webhook_attempt_delivery_id_number"), table_name="webhook_attempt")
    op.drop_table("webhook_attempt")
    op.drop_index(op.f("ix_webhook_delivery_pending_watch_id_id"), table_name="webhook_delivery")
    op.drop_index(
        op.f("ix_webhook_delivery_watch_id_change_event_id"), table_name="webhook_delivery"
    )
    op.drop_index(op.f("ix_webhook_delivery_status_next_attempt_at"), table_name="webhook_delivery")
    op.drop_table("webhook_delivery")
    op.drop_index(op.f("ix_watch_api_key_id"), table_name="watch")
    op.drop_table("watch")
    op.drop_table("webhook_dispatch_state")

"""What each document is about: answers, topics and what waits (law topics, T2).

Revision ID: 0017
Revises: 0016
Create Date: 2027-01-02

Five new tables, all empty. Nothing that exists changes, so the image before this one runs on the
new schema.

Downgrade drops them, and with them the answers that were paid for (about $31 for all documents).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NOW = sa.text("now()")


def _time(name: str, *, default: bool = True) -> sa.Column[object]:
    return sa.Column(
        name,
        sa.DateTime(timezone=True),
        server_default=NOW if default else None,
        nullable=not default,
    )


def upgrade() -> None:
    op.create_table(
        "topic_answer",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("work_id", sa.BigInteger(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("questions_version", sa.Text(), nullable=False),
        sa.Column("sent_sha256", sa.Text(), nullable=False),
        sa.Column("language", sa.Text(), nullable=False),
        sa.Column("yes", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("choices", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("choice", sa.Text(), nullable=True),
        sa.Column("input_tokens", sa.BigInteger(), nullable=False),
        sa.Column("asked_for", sa.String(32), nullable=False),
        _time("asked_at"),
        sa.Column("current", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.CheckConstraint("asked_for IN ('job', 'fill')", name=op.f("ck_topic_answer_asked_for")),
        sa.CheckConstraint(
            "input_tokens >= 0", name=op.f("ck_topic_answer_input_tokens_not_negative")
        ),
        sa.ForeignKeyConstraint(["work_id"], ["work.id"], name=op.f("fk_topic_answer_work_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_topic_answer")),
        sa.UniqueConstraint(
            "work_id",
            "questions_version",
            "sent_sha256",
            name=op.f("uq_topic_answer_work_id_questions_version_sent_sha256"),
        ),
    )
    op.create_index(
        "uq_topic_answer_current",
        "topic_answer",
        ["work_id"],
        unique=True,
        postgresql_where=sa.text("current"),
    )
    op.create_index(
        op.f("ix_topic_answer_asked_for_asked_at"), "topic_answer", ["asked_for", "asked_at"]
    )
    op.create_table(
        "topic_lost_tokens",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("asked_for", sa.String(32), nullable=False),
        sa.Column("questions_version", sa.Text(), nullable=False),
        sa.Column("input_tokens", sa.BigInteger(), nullable=False),
        _time("asked_at"),
        sa.CheckConstraint(
            "asked_for IN ('job', 'fill')", name=op.f("ck_topic_lost_tokens_asked_for")
        ),
        sa.CheckConstraint(
            "input_tokens > 0", name=op.f("ck_topic_lost_tokens_input_tokens_positive")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_topic_lost_tokens")),
    )
    op.create_table(
        "work_topic",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("work_id", sa.BigInteger(), nullable=False),
        sa.Column("topic", sa.Text(), nullable=False),
        sa.Column("position", sa.SmallInteger(), nullable=False),
        sa.Column("answer_id", sa.BigInteger(), nullable=False),
        _time("since"),
        _time("until", default=False),
        sa.CheckConstraint(
            "position BETWEEN 1 AND 3", name=op.f("ck_work_topic_position_in_range")
        ),
        sa.ForeignKeyConstraint(
            ["answer_id"], ["topic_answer.id"], name=op.f("fk_work_topic_answer_id")
        ),
        sa.ForeignKeyConstraint(["work_id"], ["work.id"], name=op.f("fk_work_topic_work_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_work_topic")),
    )
    now_only = sa.text("until IS NULL")
    op.create_index(
        "uq_work_topic_now",
        "work_topic",
        ["work_id", "topic"],
        unique=True,
        postgresql_where=now_only,
    )
    op.create_index(
        "ix_work_topic_topic_now", "work_topic", ["topic", "work_id"], postgresql_where=now_only
    )
    op.create_table(
        "topic_todo",
        sa.Column("work_id", sa.BigInteger(), autoincrement=False, nullable=False),
        _time("added_at"),
        _time("not_before"),
        sa.Column("tries", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["work_id"], ["work.id"], name=op.f("fk_topic_todo_work_id")),
        sa.PrimaryKeyConstraint("work_id", name=op.f("pk_topic_todo")),
    )
    op.create_index(op.f("ix_topic_todo_not_before"), "topic_todo", ["not_before"])
    op.create_table(
        "topic_cursor",
        sa.Column("id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("last_event_id", sa.BigInteger(), nullable=False),
        sa.Column("trouble", sa.Text(), nullable=True),
        sa.Column("trouble_times", sa.SmallInteger(), server_default="0", nullable=False),
        _time("ask_after", default=False),
        _time("updated_at"),
        sa.CheckConstraint("id = 1", name=op.f("ck_topic_cursor_one_row")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_topic_cursor")),
    )


def downgrade() -> None:
    op.drop_table("topic_cursor")
    op.drop_table("topic_todo")
    op.drop_table("work_topic")
    op.drop_table("topic_lost_tokens")
    op.drop_table("topic_answer")

"""Published texts that do not say the same as the source's file (W88).

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-31

`text_check` holds one row for each document whose text a run compared with its file and found
different, or could not compare. It starts empty, and nothing that exists changes, so the image
before this one runs on the new schema.

Downgrade drops the table, and with it what people said of the texts that they looked at.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "text_check",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("source_id", sa.BigInteger(), nullable=False),
        sa.Column("run_id", sa.BigInteger(), nullable=False),
        sa.Column("native_id", sa.Text(), nullable=False),
        sa.Column("raw_sha256", sa.Text(), nullable=False),
        sa.Column("shown_sha256", sa.Text(), nullable=True),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column(
            "kinds",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("detail", sa.Text(), nullable=False),
        sa.Column(
            "found_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "checked_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("settled_how", sa.String(32), nullable=True),
        sa.Column("settled_by", sa.Text(), nullable=True),
        sa.Column("settled_why", sa.Text(), nullable=True),
        sa.CheckConstraint("native_id <> ''", name=op.f("ck_text_check_native_id_not_empty")),
        sa.CheckConstraint(
            "state IN ('differs', 'failed', 'not_checked', 'contradicts')",
            name=op.f("ck_text_check_state"),
        ),
        sa.CheckConstraint(
            "settled_how IN ('same', 'right', 'by_hand')", name=op.f("ck_text_check_settled_how")
        ),
        sa.CheckConstraint(
            "(settled_at IS NULL) = (settled_how IS NULL)",
            name=op.f("ck_text_check_settled_with_how"),
        ),
        sa.CheckConstraint(
            "settled_how NOT IN ('right', 'by_hand') "
            "OR (coalesce(settled_by, '') <> '' AND coalesce(settled_why, '') <> '')",
            name=op.f("ck_text_check_said_with_who_and_why"),
        ),
        sa.ForeignKeyConstraint(["run_id"], ["run.id"], name=op.f("fk_text_check_run_id")),
        sa.ForeignKeyConstraint(["source_id"], ["source.id"], name=op.f("fk_text_check_source_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_text_check")),
        sa.UniqueConstraint("run_id", "native_id", name=op.f("uq_text_check_run_id_native_id")),
    )
    op.create_index(
        op.f("ix_text_check_source_id_native_id"), "text_check", ["source_id", "native_id"]
    )


def downgrade() -> None:
    op.drop_table("text_check")

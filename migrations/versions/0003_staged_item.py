"""Staged items: what a run found, kept until the pipeline judges and publishes it.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-14

Creates `staged_item` (lawc.db.models.staging). A run writes each parsed document and
each withdrawal here instead of publishing it; the pipeline applies the rows after the
run, and only for a `publishable` verdict (docs/pipeline.md). A document row carries
its raw snapshot and the parsed document as JSON; a withdrawal row carries neither.

Downgrade drops the table and every staged row with it.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STAGED_KINDS = ("document", "withdrawal")
DOCUMENT_FIELDS = (
    "(kind = 'document') = (raw_sha256 IS NOT NULL AND document IS NOT NULL) "
    "AND (kind = 'document' OR (raw_sha256 IS NULL AND document IS NULL))"
)


def upgrade() -> None:
    allowed = ", ".join(f"'{kind}'" for kind in STAGED_KINDS)
    op.create_table(
        "staged_item",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("run_id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("native_id", sa.Text(), nullable=False),
        sa.Column("expression_native_id", sa.Text(), nullable=True),
        sa.Column("language", sa.Text(), nullable=True),
        sa.Column("raw_sha256", sa.Text(), nullable=True),
        sa.Column("ref", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("document", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(f"kind IN ({allowed})", name=op.f("ck_staged_item_kind")),
        sa.CheckConstraint(DOCUMENT_FIELDS, name=op.f("ck_staged_item_document_fields")),
        sa.CheckConstraint("native_id <> ''", name=op.f("ck_staged_item_native_id_not_empty")),
        sa.ForeignKeyConstraint(
            ["raw_sha256"], ["raw_snapshot.sha256"], name=op.f("fk_staged_item_raw_sha256")
        ),
        sa.ForeignKeyConstraint(["run_id"], ["run.id"], name=op.f("fk_staged_item_run_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_staged_item")),
    )
    op.create_index(op.f("ix_staged_item_raw_sha256"), "staged_item", ["raw_sha256"])
    op.create_index(op.f("ix_staged_item_run_id_id"), "staged_item", ["run_id", "id"])


def downgrade() -> None:
    op.drop_table("staged_item")

"""Versions that we know of and do not have (W75).

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-30

`missing_version` holds one row per document (a version of a law in one language) that a
source lists and lawc could not collect, so the API can say that a newer version exists
than the one it shows. It starts empty; runs and `lawc compare --record` fill it.

Downgrade drops the table: its rows can be made again with `lawc compare --record`.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Storing a document removes its row, whatever law it is stored under. This index comes
    # first: it waits for a running publish, which writes `run` last. The foreign keys of the
    # new table lock `run`, and a wait with that lock held would be a deadlock.
    op.create_index(op.f("ix_expression_native_id"), "expression", ["native_id"])
    op.create_table(
        "missing_version",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("source_id", sa.BigInteger(), nullable=False),
        sa.Column("native_id", sa.Text(), nullable=False),
        sa.Column("work_native_id", sa.Text(), nullable=False),
        sa.Column("language", sa.Text(), nullable=False),
        sa.Column("valid_from", sa.Date(), nullable=False),
        sa.Column("name", sa.Text(), nullable=True),
        sa.Column("reason", sa.String(32), nullable=False),
        sa.Column("run_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "observed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("native_id <> ''", name=op.f("ck_missing_version_native_id_not_empty")),
        sa.CheckConstraint(
            "reason IN ('not_readable', 'not_delivered', 'not_collected')",
            name=op.f("ck_missing_version_reason"),
        ),
        sa.ForeignKeyConstraint(["run_id"], ["run.id"], name=op.f("fk_missing_version_run_id")),
        sa.ForeignKeyConstraint(
            ["source_id"], ["source.id"], name=op.f("fk_missing_version_source_id")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_missing_version")),
        sa.UniqueConstraint(
            "source_id", "native_id", name=op.f("uq_missing_version_source_id_native_id")
        ),
    )
    op.create_index(
        op.f("ix_missing_version_source_id_work_native_id"),
        "missing_version",
        ["source_id", "work_native_id"],
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_expression_native_id"), table_name="expression")
    op.drop_table("missing_version")

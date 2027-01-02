"""Who repairs an open problem of the daily email, and when that goes live (W89).

Revision ID: 0017
Revises: 0016
Create Date: 2027-01-02

`repair_note` starts empty, and nothing that exists changes, so the image before this one runs on
the new schema. The foreign key locks `source` for a moment; it is small.

Downgrade drops the table and its notes. The daily email then says of those problems that no repair
is planned.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0017"
down_revision: str | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "repair_note",
        sa.Column("source_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("about", sa.Text(), nullable=False),
        sa.Column("who", sa.Text(), nullable=False),
        sa.Column("what", sa.Text(), nullable=False),
        sa.Column("live_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("live_on", sa.Date(), nullable=True),
        sa.Column(
            "said_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "btrim(about) <> '' AND btrim(who) <> '' AND btrim(what) <> ''",
            name=op.f("ck_repair_note_says_all"),
        ),
        sa.CheckConstraint(
            "live_at IS NULL OR live_on IS NULL", name=op.f("ck_repair_note_one_go_live")
        ),
        sa.ForeignKeyConstraint(
            ["source_id"], ["source.id"], name=op.f("fk_repair_note_source_id")
        ),
        sa.PrimaryKeyConstraint("source_id", "about", name=op.f("pk_repair_note")),
    )


def downgrade() -> None:
    op.drop_table("repair_note")

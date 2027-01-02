"""Who released the first batch of a new source (W8).

Revision ID: 0016
Revises: 0015
Create Date: 2027-01-01

`first_batch_release` holds one row for each source whose first batch the owner has released
(`lawc batch release`). It starts empty, and nothing that exists changes, so the image before this
one runs on the new schema. The two foreign keys lock `source` and `run` for a moment; both are
small.

Downgrade drops the table, and with it who released what and why. A source that was released then
counts as not released: on this revision again, its next run over the limit is held until somebody
records the release anew.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "first_batch_release",
        sa.Column("source_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("run_id", sa.BigInteger(), nullable=False),
        sa.Column("works", sa.BigInteger(), nullable=False),
        sa.Column("released_by", sa.Text(), nullable=False),
        sa.Column("why", sa.Text(), nullable=False),
        sa.Column(
            "released_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("works > 0", name=op.f("ck_first_batch_release_works_positive")),
        sa.CheckConstraint(
            "btrim(released_by) <> '' AND btrim(why) <> ''",
            name=op.f("ck_first_batch_release_says_who_and_why"),
        ),
        sa.ForeignKeyConstraint(
            ["source_id"], ["source.id"], name=op.f("fk_first_batch_release_source_id")
        ),
        sa.ForeignKeyConstraint(["run_id"], ["run.id"], name=op.f("fk_first_batch_release_run_id")),
        sa.PrimaryKeyConstraint("source_id", name=op.f("pk_first_batch_release")),
    )


def downgrade() -> None:
    op.drop_table("first_batch_release")

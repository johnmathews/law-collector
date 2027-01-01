"""What a portal answered to each request of a run that only keeps daily copies (W4).

Revision ID: 0014
Revises: 0013
Create Date: 2027-01-01

`fetch_copy` holds one row for each request of such a run. It starts empty, and nothing that
exists changes, so the image before this one runs on the new schema.

Downgrade drops the table, and with it the list of what each day's copy holds. The files stay in
the store, and nothing says any more which day they belong to: a day that a portal does not serve
again is then lost. So go back only before the first copy that counts.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "fetch_copy",
        sa.Column("run_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "request_hash",
            sa.Uuid(),
            sa.Computed("(md5(request_key))::uuid", persisted=True),
            nullable=False,
        ),
        sa.Column("source_id", sa.BigInteger(), nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("status", sa.SmallInteger(), nullable=True),
        sa.Column("outcome", sa.String(32), nullable=False),
        sa.Column("request_key", sa.Text(), nullable=False),
        sa.Column("raw_sha256", sa.Text(), nullable=True),
        sa.Column("media_type", sa.Text(), nullable=True),
        sa.Column("final_url", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "outcome IN ('ok', 'not_modified', 'blocked', 'not_found', 'gone', 'throttled', "
            "'no_content', 'error')",
            name=op.f("ck_fetch_copy_outcome"),
        ),
        sa.CheckConstraint(
            "status IS NULL OR status BETWEEN 100 AND 599", name=op.f("ck_fetch_copy_http_status")
        ),
        sa.CheckConstraint("request_key <> ''", name=op.f("ck_fetch_copy_request_key_not_empty")),
        sa.ForeignKeyConstraint(
            ["raw_sha256"], ["raw_snapshot.sha256"], name=op.f("fk_fetch_copy_raw_sha256")
        ),
        sa.ForeignKeyConstraint(["run_id"], ["run.id"], name=op.f("fk_fetch_copy_run_id")),
        sa.ForeignKeyConstraint(["source_id"], ["source.id"], name=op.f("fk_fetch_copy_source_id")),
        sa.PrimaryKeyConstraint("run_id", "request_hash", name=op.f("pk_fetch_copy")),
    )


def downgrade() -> None:
    op.drop_table("fetch_copy")

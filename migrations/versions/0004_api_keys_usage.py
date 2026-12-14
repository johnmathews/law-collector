"""API keys and their daily usage (W13).

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-14

Creates `api_key` and `api_usage` (lawc.db.models.api). A key row holds the key's public
prefix and the SHA-256 of the whole key, never the key; its owner, an optional label and
quota, and when it was created and revoked. `api_usage` holds one row per key per UTC
day: admitted requests and requests refused for quota (docs/api.md).

Downgrade drops both tables, every key and all recorded usage with them.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "api_key",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("prefix", sa.Text(), nullable=False),
        sa.Column("key_sha256", sa.Text(), nullable=False),
        sa.Column("owner", sa.Text(), nullable=False),
        sa.Column("label", sa.Text(), nullable=True),
        sa.Column("daily_quota", sa.BigInteger(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("key_sha256 ~ '^[0-9a-f]{64}$'", name=op.f("ck_api_key_key_sha256_hex")),
        sa.CheckConstraint("owner <> ''", name=op.f("ck_api_key_owner_not_empty")),
        sa.CheckConstraint("prefix ~ '^[a-z0-9]{12}$'", name=op.f("ck_api_key_prefix_format")),
        sa.CheckConstraint(
            "daily_quota IS NULL OR daily_quota > 0", name=op.f("ck_api_key_daily_quota_positive")
        ),
        sa.CheckConstraint(
            "revoked_at IS NULL OR revoked_at >= created_at",
            name=op.f("ck_api_key_revoked_after_created"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_api_key")),
        sa.UniqueConstraint("key_sha256", name=op.f("uq_api_key_key_sha256")),
        sa.UniqueConstraint("prefix", name=op.f("uq_api_key_prefix")),
    )
    op.create_table(
        "api_usage",
        sa.Column("api_key_id", sa.BigInteger(), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("requests", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("throttled", sa.BigInteger(), server_default="0", nullable=False),
        sa.CheckConstraint(
            "requests >= 0 AND throttled >= 0", name=op.f("ck_api_usage_counts_not_negative")
        ),
        sa.ForeignKeyConstraint(
            ["api_key_id"], ["api_key.id"], name=op.f("fk_api_usage_api_key_id")
        ),
        sa.PrimaryKeyConstraint("api_key_id", "day", name=op.f("pk_api_usage")),
    )


def downgrade() -> None:
    op.drop_table("api_usage")
    op.drop_table("api_key")

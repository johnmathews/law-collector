"""Accounts, web sessions and sign-in attempts (W17).

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-15

Creates `account` (a subscriber: lowercase email, optional username and display name, an
argon2id password hash, disabled or not), `account_session` (a signed-in browser: the
SHA-256 of its cookie's token, its absolute end, when it was last seen, whether it was
revoked) and `login_attempt` (each sign-in attempt that checked a password, indexed by
email and by client address for throttling) (lawc.db.models.accounts). Adds
`api_key.account_id`, nullable: every existing key keeps working with no account
(docs/web-app.md).

Downgrade drops `api_key.account_id` (the keys stay) and the three tables, with every
account, session and attempt.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "account",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column("username", sa.Text(), nullable=True),
        sa.Column("display_name", sa.Text(), nullable=True),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("disabled_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("email = lower(email)", name=op.f("ck_account_email_lowercase")),
        sa.CheckConstraint("email <> ''", name=op.f("ck_account_email_not_empty")),
        sa.CheckConstraint(
            "username IS NULL OR username <> ''", name=op.f("ck_account_username_not_empty")
        ),
        sa.CheckConstraint(
            "password_hash LIKE '$argon2id$%'", name=op.f("ck_account_password_hash_argon2id")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_account")),
        sa.UniqueConstraint("email", name=op.f("uq_account_email")),
        sa.UniqueConstraint("username", name=op.f("uq_account_username")),
    )
    op.create_table(
        "account_session",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("account_id", sa.BigInteger(), nullable=False),
        sa.Column("token_sha256", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("user_agent", sa.Text(), nullable=True),
        sa.CheckConstraint(
            "token_sha256 ~ '^[0-9a-f]{64}$'", name=op.f("ck_account_session_token_sha256_hex")
        ),
        sa.CheckConstraint(
            "expires_at > created_at", name=op.f("ck_account_session_expires_after_created")
        ),
        sa.CheckConstraint(
            "user_agent IS NULL OR char_length(user_agent) <= 200",
            name=op.f("ck_account_session_user_agent_length"),
        ),
        sa.ForeignKeyConstraint(
            ["account_id"], ["account.id"], name=op.f("fk_account_session_account_id")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_account_session")),
        sa.UniqueConstraint("token_sha256", name=op.f("uq_account_session_token_sha256")),
    )
    op.create_index(
        op.f("ix_account_session_account_id"), "account_session", ["account_id"], unique=False
    )
    op.create_table(
        "login_attempt",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column("client_ip", sa.Text(), nullable=False),
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("succeeded", sa.Boolean(), nullable=False),
        sa.CheckConstraint("char_length(email) <= 320", name=op.f("ck_login_attempt_email_length")),
        sa.CheckConstraint(
            "char_length(client_ip) <= 64", name=op.f("ck_login_attempt_client_ip_length")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_login_attempt")),
    )
    op.create_index(
        op.f("ix_login_attempt_email_attempted_at"),
        "login_attempt",
        ["email", "attempted_at"],
        unique=False,
    )
    op.create_index(
        op.f("ix_login_attempt_client_ip_attempted_at"),
        "login_attempt",
        ["client_ip", "attempted_at"],
        unique=False,
    )
    op.add_column("api_key", sa.Column("account_id", sa.BigInteger(), nullable=True))
    op.create_foreign_key(
        op.f("fk_api_key_account_id"), "api_key", "account", ["account_id"], ["id"]
    )
    op.create_index(op.f("ix_api_key_account_id"), "api_key", ["account_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_api_key_account_id"), table_name="api_key")
    op.drop_constraint(op.f("fk_api_key_account_id"), "api_key", type_="foreignkey")
    op.drop_column("api_key", "account_id")
    op.drop_index(op.f("ix_login_attempt_client_ip_attempted_at"), table_name="login_attempt")
    op.drop_index(op.f("ix_login_attempt_email_attempted_at"), table_name="login_attempt")
    op.drop_table("login_attempt")
    op.drop_index(op.f("ix_account_session_account_id"), table_name="account_session")
    op.drop_table("account_session")
    op.drop_table("account")

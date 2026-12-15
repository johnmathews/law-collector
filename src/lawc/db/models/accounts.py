"""Accounts (W17): who signs in to the web app, their sessions, and every sign-in attempt.

- `account`: one subscriber. The operator creates it (`lawc accounts create`); there is
  no self sign-up in the beta. The email is stored lowercase. The password is stored only
  as an argon2id hash (a PHC string, `lawc.accounts.passwords`). An account is disabled,
  never deleted, so its keys keep their owner.
- `account_session`: one signed-in browser. The browser holds a random token in a cookie;
  the table holds only the token's SHA-256. A session ends at `expires_at`, after the idle
  timeout since `last_seen_at`, or when `revoked_at` is set (sign-out, a new password,
  disabling the account).
- `login_attempt`: one sign-in attempt that checked a password, for throttling by email
  and by client address (`lawc.accounts.service.authenticate`).

An API key may belong to an account (`api_key.account_id`, `lawc.db.models.api`).
docs/web-app.md explains the design; migration `0008` creates the tables.
"""

from datetime import datetime

from sqlalchemy import CheckConstraint, ForeignKey, Identity, Index, func
from sqlalchemy.orm import Mapped, mapped_column

from lawc.db.models.base import Base

SHA256_HEX = "^[0-9a-f]{64}$"


class Account(Base):
    """A subscriber who signs in to the web app and owns API keys."""

    __tablename__ = "account"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    # Lowercase, as typed otherwise; the sign-in name.
    email: Mapped[str] = mapped_column(unique=True)
    username: Mapped[str | None] = mapped_column(unique=True)
    display_name: Mapped[str | None]
    # argon2id, as a PHC string: `$argon2id$v=19$m=...,t=...,p=...$<salt>$<hash>`.
    password_hash: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    disabled_at: Mapped[datetime | None]

    __table_args__ = (
        CheckConstraint("email = lower(email)", name="email_lowercase"),
        CheckConstraint("email <> ''", name="email_not_empty"),
        CheckConstraint("username IS NULL OR username <> ''", name="username_not_empty"),
        CheckConstraint("password_hash LIKE '$argon2id$%'", name="password_hash_argon2id"),
    )


class AccountSession(Base):
    """One signed-in browser: the hash of its cookie's token, and when it ends."""

    __tablename__ = "account_session"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("account.id"), index=True)
    # SHA-256 (lowercase hex) of the cookie's token; the token itself is never stored.
    token_sha256: Mapped[str] = mapped_column(unique=True)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    # The absolute end, however active the session is.
    expires_at: Mapped[datetime]
    # The last request, written at most once a minute; the idle timeout counts from it.
    last_seen_at: Mapped[datetime]
    revoked_at: Mapped[datetime | None]
    # The browser's User-Agent at sign-in, cut to 200 characters, for the owner's eyes.
    user_agent: Mapped[str | None]

    __table_args__ = (
        CheckConstraint(f"token_sha256 ~ '{SHA256_HEX}'", name="token_sha256_hex"),
        CheckConstraint("expires_at > created_at", name="expires_after_created"),
        CheckConstraint(
            "user_agent IS NULL OR char_length(user_agent) <= 200", name="user_agent_length"
        ),
    )


class LoginAttempt(Base):
    """One sign-in attempt that checked a password, and whether it succeeded."""

    __tablename__ = "login_attempt"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    # As typed, lowercased; it need not belong to an account.
    email: Mapped[str]
    # The client's address, or what the trusted proxy's header said it was.
    client_ip: Mapped[str]
    attempted_at: Mapped[datetime]
    succeeded: Mapped[bool]

    __table_args__ = (
        CheckConstraint("char_length(email) <= 320", name="email_length"),
        CheckConstraint("char_length(client_ip) <= 64", name="client_ip_length"),
        Index(None, "email", "attempted_at"),
        Index(None, "client_ip", "attempted_at"),
    )

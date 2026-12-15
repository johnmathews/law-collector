"""Web sessions: a random token in an HttpOnly cookie, only its hash in the database.

`start_session` draws 32 bytes from `secrets` for every sign-in, so a browser never keeps
a token it had before signing in (no session fixation). The database holds the token's
SHA-256: a copy of the table opens no session.

`session_for` finds the signed-in account for a cookie's token. A session ends at
`expires_at` (`web_session_max_age_hours` after sign-in, however active), after
`web_session_idle_hours` without a request, when it is revoked, or when its account is
disabled. It writes `last_seen_at` at most once a minute, so reads stay reads.

The CSRF token is derived from the session token (HMAC-SHA256, `csrf_token_for`), so it
is never stored and stays the same for the session's life. The web app reads it from the
sign-in answer or `GET /app/api/session` and sends it in `X-CSRF-Token`. Knowing it does
not reveal the session token.
"""

import base64
import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.accounts.emails import is_demo_email
from lawc.config import Settings
from lawc.db.models.accounts import Account, AccountSession

SESSION_COOKIE = "lawc_session"
COOKIE_PATH = "/app"
TOKEN_BYTES = 32
# `secrets.token_urlsafe(32)`: 43 characters of base64url.
_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{43}")
TOUCH_INTERVAL = timedelta(minutes=1)
USER_AGENT_LENGTH = 200
_CSRF_CONTEXT = b"lawc-csrf-v1"


def hash_token(token: str) -> str:
    """The SHA-256 (lowercase hex) of a session token: the only form the database holds."""
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def csrf_token_for(token: str) -> str:
    """The session's CSRF token: an HMAC of a fixed label, keyed by the session token."""
    digest = hmac.new(token.encode("ascii"), _CSRF_CONTEXT, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _well_formed(token: str) -> bool:
    return _TOKEN_PATTERN.fullmatch(token) is not None


@dataclass(frozen=True, slots=True)
class StartedSession:
    """A session just started. `token` exists only here and in the browser's cookie."""

    session_id: int
    token: str = field(repr=False)
    csrf_token: str = field(repr=False)
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class ActiveSession:
    """A session that is still valid, and its account."""

    session_id: int
    account_id: int
    email: str
    username: str | None
    display_name: str | None
    created_at: datetime
    expires_at: datetime
    csrf_token: str = field(repr=False)


async def start_session(
    session: AsyncSession,
    *,
    account_id: int,
    settings: Settings,
    now: datetime,
    user_agent: str | None = None,
) -> StartedSession:
    """Start a session for the account in the caller's transaction."""
    token = secrets.token_urlsafe(TOKEN_BYTES)
    expires_at = now + timedelta(hours=settings.web_session_max_age_hours)
    row = AccountSession(
        account_id=account_id,
        token_sha256=hash_token(token),
        created_at=now,
        expires_at=expires_at,
        last_seen_at=now,
        user_agent=user_agent[:USER_AGENT_LENGTH] if user_agent else None,
    )
    session.add(row)
    await session.flush()
    return StartedSession(
        session_id=row.id, token=token, csrf_token=csrf_token_for(token), expires_at=expires_at
    )


async def session_for(
    session: AsyncSession, token: str, *, settings: Settings, now: datetime
) -> ActiveSession | None:
    """The valid session with this token, or None; touches `last_seen_at` once a minute.

    The demo account's sessions count only where demo credentials are allowed, as its
    sign-in does (`lawc.accounts.service.authenticate`).
    """
    if not _well_formed(token):
        return None
    found = (
        await session.execute(
            select(AccountSession, Account)
            .join(Account, Account.id == AccountSession.account_id)
            .where(AccountSession.token_sha256 == hash_token(token))
        )
    ).one_or_none()
    if found is None:
        return None
    row, account = found
    idle = timedelta(hours=settings.web_session_idle_hours)
    if (
        row.revoked_at is not None
        or account.disabled_at is not None
        or now >= row.expires_at
        or now - row.last_seen_at >= idle
        or (is_demo_email(account.email, settings) and not settings.demo_credentials_allowed)
    ):
        return None
    if now - row.last_seen_at >= TOUCH_INTERVAL:
        row.last_seen_at = now
        await session.flush()
    return ActiveSession(
        session_id=row.id,
        account_id=account.id,
        email=account.email,
        username=account.username,
        display_name=account.display_name,
        created_at=account.created_at,
        expires_at=row.expires_at,
        csrf_token=csrf_token_for(token),
    )


async def end_session(session: AsyncSession, token: str, *, now: datetime) -> bool:
    """Revoke the session with this token; False when there is no such open session."""
    if not _well_formed(token):
        return False
    ended = await session.scalar(
        update(AccountSession)
        .where(
            AccountSession.token_sha256 == hash_token(token),
            AccountSession.revoked_at.is_(None),
        )
        .values(revoked_at=now)
        .returning(AccountSession.id)
    )
    return ended is not None


async def end_account_sessions(session: AsyncSession, account_id: int, *, now: datetime) -> int:
    """Revoke every open session of the account; how many there were."""
    ended = await session.scalars(
        update(AccountSession)
        .where(AccountSession.account_id == account_id, AccountSession.revoked_at.is_(None))
        .values(revoked_at=now)
        .returning(AccountSession.id)
    )
    return len(ended.all())


def dead_sessions(settings: Settings, now: datetime) -> Any:
    """The condition of a session that can never be valid again: revoked, past its
    lifetime, or idle past the timeout."""
    idle_since = now - timedelta(hours=settings.web_session_idle_hours)
    return or_(
        AccountSession.revoked_at.is_not(None),
        AccountSession.expires_at <= now,
        AccountSession.last_seen_at <= idle_since,
    )


async def delete_dead_sessions(
    session: AsyncSession,
    *,
    settings: Settings,
    now: datetime,
    account_id: int | None = None,
    limit: int | None = None,
) -> int:
    """Delete dead sessions: the account's, or up to `limit` of anyone's; how many."""
    ids = select(AccountSession.id).where(dead_sessions(settings, now))
    if account_id is not None:
        ids = ids.where(AccountSession.account_id == account_id)
    if limit is not None:
        ids = ids.limit(limit)
    deleted = await session.scalars(
        delete(AccountSession).where(AccountSession.id.in_(ids)).returning(AccountSession.id)
    )
    return len(deleted.all())

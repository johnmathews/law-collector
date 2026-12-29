"""Accounts in the database: create, set a password, disable, list, sign in, prune.

The operator creates accounts (`lawc accounts create`); there is no self sign-up and no
password reset by email in the beta. A new password or a disabled account ends every
session of the account. These functions work in the caller's transaction, except
`authenticate` and `sweep_if_due`, which take the session factory and keep their
transactions short.

`authenticate` decides a sign-in attempt in three steps:

1. **Reserve, in a short transaction.** Take Postgres advisory locks on the email, then
   on the client key (always in that order, so two attempts never wait on each other in
   a cycle). Delete this email's and this client's attempts that left the window. Count
   failed attempts in the last `account_login_window_seconds`, for three keys:

   - the (email, client) pair, after the pair's last success:
     `account_login_max_failures` (5);
   - the email from anywhere, after its last success: `account_login_email_max_failures`
     (50);
   - the client, every failure: `account_login_ip_max_failures` (20).

   At any limit the attempt is throttled, with the seconds until the oldest counted
   failure leaves the window, and nothing is recorded. Otherwise the attempt is recorded
   at once, as a failure, and the transaction commits. The reservation is what makes the
   count atomic: an attempt waiting on the lock sees every attempt before it, finished
   or not, so a burst gets no more guesses than the limit.
2. **Check the password, with no transaction open,** in a worker thread, at most
   `account_password_hash_concurrency` at once (`passwords.run_bounded`). An unknown
   email, and the demo email where demo credentials are not allowed, are checked
   against a dummy hash, so their answer takes as long as a wrong password's.
3. **Confirm, in a second short transaction.** A matching password of an account that
   is still enabled, with the hash that was checked, turns the reserved row into a
   success, replaces a hash made with weaker parameters, and deletes the account's dead
   sessions.

The client key is the address, or for IPv6 its /64 network (`client_key`): one host
holds a whole /64, so per-address counting would not throttle it.
"""

import asyncio
import ipaddress
import logging
import math
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from sqlalchemy import ColumnElement, and_, delete, func, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.accounts import passwords
from lawc.accounts.emails import is_demo_email, normalise_email
from lawc.accounts.sessions import delete_dead_sessions, end_account_sessions
from lawc.config import Settings
from lawc.db.models.accounts import Account, LoginAttempt
from lawc.db.models.api import ApiKey

log = logging.getLogger(__name__)

MAX_EMAIL_LENGTH = 320
MAX_CLIENT_IP_LENGTH = 64


class AccountExistsError(ValueError):
    """An account already has this email or username."""


class UnknownAccountError(LookupError):
    """No account has this email."""


def checked_email(email: str) -> str:
    """The normalised email, or ValueError when it cannot be an email address."""
    email = normalise_email(email)
    if not email:
        msg = "an email address must not be blank"
        raise ValueError(msg)
    if len(email) > MAX_EMAIL_LENGTH:
        msg = f"an email address is at most {MAX_EMAIL_LENGTH} characters long"
        raise ValueError(msg)
    local, at, domain = email.rpartition("@")
    if not at or not local or "." not in domain.strip(".") or any(c.isspace() for c in email):
        msg = f"{email!r} is not an email address"
        raise ValueError(msg)
    return email


def _optional(value: str | None) -> str | None:
    return (value.strip() or None) if value is not None else None


async def account_by_email(
    session: AsyncSession, email: str, *, for_update: bool = False
) -> Account | None:
    """The account with this email (any case), or None."""
    query = select(Account).where(Account.email == normalise_email(email))
    if for_update:
        query = query.with_for_update()
    account: Account | None = await session.scalar(query)
    return account


async def create_account(
    session: AsyncSession,
    *,
    email: str,
    password: str,
    username: str | None = None,
    display_name: str | None = None,
) -> Account:
    """Create an account. Raises ValueError for a bad email or password, and
    AccountExistsError when the email or username is taken."""
    email = checked_email(email)
    passwords.check_new_password(password)
    username, display_name = _optional(username), _optional(display_name)
    if await account_by_email(session, email) is not None:
        msg = f"an account with the email {email} already exists"
        raise AccountExistsError(msg)
    if username is not None and await session.scalar(
        select(Account.id).where(Account.username == username)
    ):
        msg = f"the username {username} is taken"
        raise AccountExistsError(msg)
    password_hash = await asyncio.to_thread(passwords.hash_password, password)
    account = Account(
        email=email, username=username, display_name=display_name, password_hash=password_hash
    )
    session.add(account)
    await session.flush()
    await session.refresh(account)
    return account


async def set_password(
    session: AsyncSession, *, email: str, password: str, now: datetime
) -> Account:
    """Set the account's password and end its sessions. Raises ValueError for a password
    that may not be set, UnknownAccountError when no account has the email."""
    passwords.check_new_password(password)
    account = await account_by_email(session, email, for_update=True)
    if account is None:
        msg = f"no account has the email {normalise_email(email)}"
        raise UnknownAccountError(msg)
    account.password_hash = await asyncio.to_thread(passwords.hash_password, password)
    await end_account_sessions(session, account.id, now=now)
    await session.flush()
    return account


@dataclass(frozen=True, slots=True)
class Disabled:
    """A disabled account: when, whether it already was, and the keys it still holds."""

    email: str
    disabled_at: datetime
    already: bool
    active_keys: list[str]


async def disable_account(session: AsyncSession, *, email: str, now: datetime) -> Disabled:
    """Disable the account (keeping the first date) and end its sessions. Its keys keep
    working on /v1 until revoked. Raises UnknownAccountError when no account has it."""
    account = await account_by_email(session, email, for_update=True)
    if account is None:
        msg = f"no account has the email {normalise_email(email)}"
        raise UnknownAccountError(msg)
    already = account.disabled_at is not None
    if account.disabled_at is None:
        account.disabled_at = now
    await end_account_sessions(session, account.id, now=now)
    await session.flush()
    keys = await session.scalars(
        select(ApiKey.prefix)
        .where(ApiKey.account_id == account.id, ApiKey.revoked_at.is_(None))
        .order_by(ApiKey.id)
    )
    return Disabled(
        email=account.email,
        disabled_at=account.disabled_at,
        already=already,
        active_keys=list(keys),
    )


@dataclass(frozen=True, slots=True)
class AccountListing:
    """One account as `lawc accounts list` shows it."""

    email: str
    username: str | None
    display_name: str | None
    created_at: datetime
    disabled_at: datetime | None
    active_keys: int


async def list_accounts(session: AsyncSession) -> list[AccountListing]:
    """Every account, oldest first, with how many keys it holds that are not revoked."""
    keys = (
        select(ApiKey.account_id, func.count().label("active"))
        .where(ApiKey.revoked_at.is_(None), ApiKey.account_id.is_not(None))
        .group_by(ApiKey.account_id)
        .subquery()
    )
    rows = await session.execute(
        select(Account, keys.c.active)
        .outerjoin(keys, keys.c.account_id == Account.id)
        .order_by(Account.created_at, Account.id)
    )
    return [
        AccountListing(
            email=account.email,
            username=account.username,
            display_name=account.display_name,
            created_at=account.created_at,
            disabled_at=account.disabled_at,
            active_keys=active or 0,
        )
        for account, active in rows
    ]


# --- signing in ---------------------------------------------------------------------- #


class SignInOutcome(StrEnum):
    SIGNED_IN = "signed_in"
    REFUSED = "refused"
    THROTTLED = "throttled"


@dataclass(frozen=True, slots=True)
class SignIn:
    """How a sign-in attempt ended: the account, or why not, and for a throttled one how
    many seconds until the next attempt is checked."""

    outcome: SignInOutcome
    account: Account | None = None
    retry_after: int | None = None


async def _wait(
    session: AsyncSession,
    which: ColumnElement[bool],
    *,
    since: datetime,
    limit: int,
    window: timedelta,
    now: datetime,
) -> int | None:
    """Seconds until fewer than `limit` failures since `since` remain, or None if fewer
    already do."""
    failures = list(
        await session.scalars(
            select(LoginAttempt.attempted_at)
            .where(which, LoginAttempt.succeeded.is_(False), LoginAttempt.attempted_at > since)
            .order_by(LoginAttempt.attempted_at.desc())
            .limit(limit)
        )
    )
    if len(failures) < limit:
        return None
    return max(1, math.ceil((failures[-1] + window - now).total_seconds()))


# Two-key advisory locks: the first key keeps emails and clients in separate spaces, so
# an email's lock can never collide with a client's and the fixed order holds. The comment
# names the table it guards: `lawc.db.session` shortens the errors of the account tables.
_LOCK = text("SELECT pg_advisory_xact_lock(:space, hashtext(:key)) /* login_attempt */")
_EMAIL_LOCKS = 7101
_CLIENT_LOCKS = 7102


def client_key(address: str) -> str:
    """What sign-in throttling counts a client by: an IPv4 address, an IPv6 /64 network
    (an IPv4-mapped IPv6 address as its IPv4 address), or the text as given when it is
    not an address."""
    address = address.strip()
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return address[:MAX_CLIENT_IP_LENGTH]
    if isinstance(parsed, ipaddress.IPv6Address):
        if parsed.ipv4_mapped is not None:
            return str(parsed.ipv4_mapped)
        return str(ipaddress.IPv6Network(f"{parsed}/64", strict=False))
    return str(parsed)


async def _last_success(
    session: AsyncSession, which: ColumnElement[bool], after: datetime
) -> datetime:
    found = await session.scalar(
        select(func.max(LoginAttempt.attempted_at)).where(
            which, LoginAttempt.succeeded.is_(True), LoginAttempt.attempted_at > after
        )
    )
    return found or after


async def _throttle(
    session: AsyncSession, *, email: str, client: str, now: datetime, settings: Settings
) -> int | None:
    """Seconds until this attempt may be checked, or None when it may be now."""
    window = timedelta(seconds=settings.account_login_window_seconds)
    start = now - window
    by_email = LoginAttempt.email == email
    by_client = LoginAttempt.client_ip == client
    pair = and_(by_email, by_client)
    limits = [
        (pair, await _last_success(session, pair, start), settings.account_login_max_failures),
        (
            by_email,
            await _last_success(session, by_email, start),
            settings.account_login_email_max_failures,
        ),
        (by_client, start, settings.account_login_ip_max_failures),
    ]
    waits = [
        await _wait(session, which, since=since, limit=limit, window=window, now=now)
        for which, since, limit in limits
    ]
    found = [wait for wait in waits if wait is not None]
    return max(found) if found else None


@dataclass(frozen=True, slots=True)
class _Reserved:
    attempt_id: int
    account_id: int | None
    password_hash: str | None


async def _reserve(
    sessions: async_sessionmaker[AsyncSession],
    *,
    email: str,
    client: str,
    now: datetime,
    settings: Settings,
) -> int | _Reserved:
    """Step 1: the seconds to wait, or the reserved attempt and what to check it against."""
    async with sessions.begin() as session:
        await session.execute(_LOCK, {"space": _EMAIL_LOCKS, "key": email})
        await session.execute(_LOCK, {"space": _CLIENT_LOCKS, "key": client})
        window_start = now - timedelta(seconds=settings.account_login_window_seconds)
        await session.execute(
            delete(LoginAttempt).where(
                or_(LoginAttempt.email == email, LoginAttempt.client_ip == client),
                LoginAttempt.attempted_at <= window_start,
            )
        )
        wait = await _throttle(session, email=email, client=client, now=now, settings=settings)
        if wait is not None:
            return wait
        account = await account_by_email(session, email)
        if is_demo_email(email, settings) and not settings.demo_credentials_allowed:
            account = None
        attempt = LoginAttempt(email=email, client_ip=client, attempted_at=now, succeeded=False)
        session.add(attempt)
        await session.flush()
        if account is None or account.disabled_at is not None:
            return _Reserved(attempt.id, None, None)
        return _Reserved(attempt.id, account.id, account.password_hash)


async def authenticate(
    sessions: async_sessionmaker[AsyncSession],
    *,
    email: str,
    password: str,
    client_ip: str,
    now: datetime,
    settings: Settings,
) -> SignIn:
    """Decide one sign-in attempt (see the module's docstring) and record it."""
    email = normalise_email(email)[:MAX_EMAIL_LENGTH]
    reserved = await _reserve(
        sessions, email=email, client=client_key(client_ip), now=now, settings=settings
    )
    if isinstance(reserved, int):
        return SignIn(SignInOutcome.THROTTLED, retry_after=reserved)

    limit = settings.account_password_hash_concurrency
    checked = reserved.password_hash
    if reserved.account_id is None or checked is None:
        # A disabled account is checked against the dummy hash too: the same time, the
        # same answer.
        await passwords.run_bounded(limit, passwords.verify_dummy, password)
        return SignIn(SignInOutcome.REFUSED)
    if not await passwords.run_bounded(limit, passwords.verify_password, checked, password):
        return SignIn(SignInOutcome.REFUSED)
    rehashed = None
    if passwords.needs_rehash(checked):
        rehashed = await passwords.run_bounded(
            limit, passwords.hash_password, password, check=False
        )

    async with sessions.begin() as session:
        account = await session.scalar(
            select(Account).where(Account.id == reserved.account_id).with_for_update()
        )
        # The password was set or the account disabled while the password was checked.
        if account is None or account.disabled_at is not None or account.password_hash != checked:
            return SignIn(SignInOutcome.REFUSED)
        await session.execute(
            update(LoginAttempt)
            .where(LoginAttempt.id == reserved.attempt_id)
            .values(succeeded=True)
        )
        if rehashed is not None:
            account.password_hash = rehashed
        await delete_dead_sessions(session, settings=settings, now=now, account_id=account.id)
        await session.flush()
    return SignIn(SignInOutcome.SIGNED_IN, account=account)


# --- pruning ----------------------------------------------------------------------------- #

PRUNE_BATCH = 1000
SWEEP_INTERVAL_SECONDS = 600.0
_monotonic = time.monotonic
_next_sweep = 0.0


@dataclass(frozen=True, slots=True)
class Pruned:
    """How many sign-in attempts and dead sessions one prune deleted."""

    attempts: int
    sessions: int


async def prune(
    session: AsyncSession, *, now: datetime, settings: Settings, limit: int | None = PRUNE_BATCH
) -> Pruned:
    """Delete up to `limit` sign-in attempts that left the throttling window, and up to
    `limit` dead sessions (revoked, expired or idle), in the caller's transaction."""
    window_start = now - timedelta(seconds=settings.account_login_window_seconds)
    ids = select(LoginAttempt.id).where(LoginAttempt.attempted_at <= window_start)
    if limit is not None:
        ids = ids.limit(limit)
    attempts = await session.scalars(
        delete(LoginAttempt).where(LoginAttempt.id.in_(ids)).returning(LoginAttempt.id)
    )
    dead = await delete_dead_sessions(session, settings=settings, now=now, limit=limit)
    return Pruned(attempts=len(attempts.all()), sessions=dead)


async def sweep_if_due(
    sessions: async_sessionmaker[AsyncSession], *, now: datetime, settings: Settings
) -> Pruned | None:
    """One bounded `prune`, at most once per `SWEEP_INTERVAL_SECONDS` in this process;
    None when it is not due. Called after a sign-in, so no job is needed.

    Housekeeping never fails the caller: a prune that raises is logged and answers None,
    and the next sweep waits the full interval, so a database in trouble is not retried
    on every sign-in.
    """
    global _next_sweep
    moment = _monotonic()
    if moment < _next_sweep:
        return None
    _next_sweep = moment + SWEEP_INTERVAL_SECONDS
    try:
        async with sessions.begin() as session:
            return await prune(session, now=now, settings=settings)
    except Exception:
        log.exception(
            "the sign-in sweep failed; old sign-in attempts and dead sessions stay until "
            "the next one",
            extra={"retry_in_seconds": SWEEP_INTERVAL_SECONDS},
        )
        return None

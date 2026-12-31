"""API keys: their format, issuing and revoking them, and checking the key on a request.

A key is `lawc_<prefix>_<secret>` (docs/api.md §3): a 12-character public prefix that
finds the key's row, and a 43-character secret with 256 bits from `secrets`. The
database holds only the SHA-256 of the whole key; the secret never reaches it, and no
log line holds it. A request sends the key as `Authorization: Bearer <key>`.

`require_api_key` is the FastAPI dependency every `/v1` data route runs (through
`lawc.api.metering`). It refuses a request with one of three 401 problems: no key
(`missing-api-key`), a key that is not accepted (`invalid-api-key`: not a bearer token,
not shaped like a key, unknown, or a known prefix with the wrong secret, all alike), and
a revoked key (`revoked-api-key`, which needs the whole key). Every request reads the
key's row, so revoking takes effect at once. A request never creates a row: the local
demo key is seeded by `lawc keys demo` (`ensure_demo_key`), and only where LAWC_ENV=local
was set explicitly (`Settings.demo_credentials_allowed`).

`ApiContext` is what the API's dependencies read: the settings, the session factory, the
source registry and the clock. `create_app` puts one on `app.state.lawc`.
"""

import hashlib
import hmac
import logging
import re
import secrets
import string
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Annotated, NoReturn

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from prometheus_client import Counter
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.api.errors import ProblemError, ProblemType, problem_type
from lawc.collectors.registry import Registry
from lawc.config import Settings
from lawc.db.models.api import ApiKey, ApiUsage
from lawc.product import PRODUCT

log = logging.getLogger("lawc.api")

Clock = Callable[[], datetime]

KEY_START = "lawc_"
PREFIX_LENGTH = 12
SECRET_LENGTH = 43
KEY_LENGTH = len(KEY_START) + PREFIX_LENGTH + 1 + SECRET_LENGTH  # 61
PREFIX_ALPHABET = string.ascii_lowercase + string.digits
SECRET_ALPHABET = string.ascii_letters + string.digits
KEY_PATTERN = re.compile(
    rf"^{KEY_START}([a-z0-9]{{{PREFIX_LENGTH}}})_([A-Za-z0-9]{{{SECRET_LENGTH}}})$"
)
# An identifier, not the product's name (lawc.product): clients may match on it.
REALM = "law-collector"

# The local demo key (docs/api.md §9): public on purpose, like the demo login, in the
# real key format. Only a process with LAWC_ENV=local set explicitly accepts it, once
# `lawc keys demo` has seeded its row; any other process, including one that left
# LAWC_ENV to its default, refuses its prefix before reading the database.
DEMO_PREFIX = "demo00000000"
DEMO_API_KEY = f"{KEY_START}{DEMO_PREFIX}_LocalDemoKeyNeverAcceptedInProduction000000"

AUTH_FAILURES = Counter(
    "lawc_api_auth_failures",
    "API requests refused because of their key, by problem type.",
    ["problem"],
)

MISSING_API_KEY = problem_type(
    "missing-api-key",
    401,
    "API key missing",
    "The request carries no API key in its Authorization header. Every /v1 endpoint needs "
    f"one, sent as `Authorization: Bearer <your key>`. {PRODUCT} is in an invite-only "
    "beta: keys are issued by its operator.",
)
INVALID_API_KEY = problem_type(
    "invalid-api-key",
    401,
    "API key not accepted",
    f"The Authorization header does not hold a {PRODUCT} key that exists: it is not a "
    "bearer token, not shaped like a key, or no such key exists. Keys are shown only once; "
    "a lost key is replaced, not recovered.",
)
REVOKED_API_KEY = problem_type(
    "revoked-api-key",
    401,
    "API key revoked",
    "The key was revoked and no longer works. Ask for a new key.",
)

# Registers the security scheme in the OpenAPI description; the header is parsed below.
bearer_scheme = HTTPBearer(
    auto_error=False,
    scheme_name="apiKey",
    bearerFormat="lawc_<prefix>_<secret>",
    description="Your API key, sent as `Authorization: Bearer <key>`. The key is shown "
    "once, when it is created; ask the operator for one during the invite-only beta.",
)


# --- the app's context ------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class ApiContext:
    """What the API's dependencies read: settings, sessions, the registry and the clock."""

    settings: Settings
    session_factory: async_sessionmaker[AsyncSession]
    registry: Registry
    clock: Clock


def api_context(request: Request) -> ApiContext:
    """The app's `ApiContext` (a FastAPI dependency)."""
    context = request.app.state.lawc
    if not isinstance(context, ApiContext):  # pragma: no cover - create_app always sets it
        msg = "app.state.lawc is not an ApiContext; build the app with lawc.api.create_app"
        raise TypeError(msg)
    return context


# --- the key itself ---------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class ParsedKey:
    """A key split into its public prefix and its secret. Printing it shows the prefix only."""

    prefix: str
    secret: str = field(repr=False)

    def __str__(self) -> str:
        return f"{KEY_START}{self.prefix}_..."


def generate_key() -> str:
    """A new key: a random prefix and a 256-bit secret, both from `secrets`."""
    prefix = "".join(secrets.choice(PREFIX_ALPHABET) for _ in range(PREFIX_LENGTH))
    secret = "".join(secrets.choice(SECRET_ALPHABET) for _ in range(SECRET_LENGTH))
    return f"{KEY_START}{prefix}_{secret}"


def parse_key(value: str) -> ParsedKey | None:
    """The key's prefix and secret, or None when `value` is not shaped like a key."""
    match = KEY_PATTERN.match(value)
    if match is None:
        return None
    return ParsedKey(prefix=match.group(1), secret=match.group(2))


def hash_key(key: str) -> str:
    """The SHA-256 (lowercase hex) of the whole key: the only form the database holds."""
    return hashlib.sha256(key.encode("ascii")).hexdigest()


# --- issuing, revoking and listing (the `lawc keys` command) ---------------------- #


@dataclass(frozen=True, slots=True)
class IssuedKey:
    """A key just created. `key` exists only here: show it once, then forget it."""

    key: str = field(repr=False)
    key_id: int
    prefix: str
    owner: str
    label: str | None
    daily_quota: int | None


@dataclass(frozen=True, slots=True)
class Revocation:
    """A revoked key: who it belonged to, when it was revoked, and whether it already was."""

    prefix: str
    owner: str
    revoked_at: datetime
    already: bool


@dataclass(frozen=True, slots=True)
class KeyListing:
    """One key as `lawc keys list` shows it."""

    prefix: str
    owner: str
    label: str | None
    daily_quota: int | None
    created_at: datetime
    revoked_at: datetime | None
    last_used: date | None


async def create_key(
    session: AsyncSession,
    *,
    owner: str,
    label: str | None = None,
    daily_quota: int | None = None,
    account_id: int | None = None,
) -> IssuedKey:
    """Create a key in the caller's transaction and return it, with the only copy of the key.

    `account_id` is the account that manages it in the web app; None for a key the operator
    issues. Raises ValueError for a blank owner or a quota below 1.
    """
    owner = owner.strip()
    if not owner:
        msg = "the owner must not be blank: give a name or an email"
        raise ValueError(msg)
    if daily_quota is not None and daily_quota < 1:
        msg = f"the daily quota must be at least 1, not {daily_quota}"
        raise ValueError(msg)
    if label is not None:
        label = label.strip() or None
    for _ in range(5):
        key = generate_key()
        parsed = parse_key(key)
        if parsed is None or parsed.prefix == DEMO_PREFIX:
            continue
        key_id = await session.scalar(
            pg_insert(ApiKey)
            .values(
                prefix=parsed.prefix,
                key_sha256=hash_key(key),
                owner=owner,
                label=label,
                daily_quota=daily_quota,
                account_id=account_id,
            )
            .on_conflict_do_nothing()
            .returning(ApiKey.id)
        )
        if key_id is not None:
            return IssuedKey(
                key=key,
                key_id=key_id,
                prefix=parsed.prefix,
                owner=owner,
                label=label,
                daily_quota=daily_quota,
            )
    msg = "could not draw an unused key prefix in five tries"  # pragma: no cover
    raise RuntimeError(msg)  # pragma: no cover


async def revoke_key(session: AsyncSession, prefix: str) -> Revocation | None:
    """Revoke the key with this prefix (keeping the first date if it already was).

    Returns None when no key has the prefix.
    """
    row = await session.scalar(select(ApiKey).where(ApiKey.prefix == prefix).with_for_update())
    if row is None:
        return None
    if row.revoked_at is not None:
        return Revocation(
            prefix=row.prefix, owner=row.owner, revoked_at=row.revoked_at, already=True
        )
    revoked_at = await session.scalar(
        update(ApiKey)
        .where(ApiKey.id == row.id)
        .values(revoked_at=func.now())
        .returning(ApiKey.revoked_at)
    )
    if revoked_at is None:  # pragma: no cover - the row is locked and the update sets it
        msg = f"revoking {prefix} did not record a time"
        raise RuntimeError(msg)
    return Revocation(prefix=row.prefix, owner=row.owner, revoked_at=revoked_at, already=False)


async def list_keys(session: AsyncSession, *, account_id: int | None = None) -> list[KeyListing]:
    """Every key, oldest first, with the last UTC day it made a counted request; only the
    account's keys when `account_id` is given."""
    usage = select(ApiUsage.api_key_id, func.max(ApiUsage.day).label("day")).where(
        ApiUsage.requests > 0
    )
    keys = select(ApiKey)
    if account_id is not None:
        # Both sides are scoped, so one account's listing reads only its own keys' usage.
        keys = keys.where(ApiKey.account_id == account_id)
        usage = usage.join(ApiKey, ApiKey.id == ApiUsage.api_key_id).where(
            ApiKey.account_id == account_id
        )
    last_used = usage.group_by(ApiUsage.api_key_id).subquery()
    query = (
        keys.add_columns(last_used.c.day)
        .outerjoin(last_used, last_used.c.api_key_id == ApiKey.id)
        .order_by(ApiKey.created_at, ApiKey.id)
    )
    rows = await session.execute(query)
    return [
        KeyListing(
            prefix=key.prefix,
            owner=key.owner,
            label=key.label,
            daily_quota=key.daily_quota,
            created_at=key.created_at,
            revoked_at=key.revoked_at,
            last_used=day,
        )
        for key, day in rows
    ]


@dataclass(frozen=True, slots=True)
class DemoKey:
    """The demo key's row after `ensure_demo_key`: whether this call created it, and when
    it was revoked, if it was."""

    created: bool
    owner: str
    label: str | None
    revoked_at: datetime | None


def demo_key_refusal(settings: Settings) -> str | None:
    """Why these settings may not seed or accept the demo key, or None when they may."""
    if settings.demo_credentials_allowed:
        return None
    if not settings.env_declared:
        return "LAWC_ENV is not set, which counts as not local"
    return f"LAWC_ENV={settings.env}"


async def ensure_demo_key(session: AsyncSession, settings: Settings) -> DemoKey:
    """Seed the demo key's row (owner: the demo login) in the caller's transaction.

    Idempotent: an existing row is left as it is, revoked or not. Raises PermissionError
    unless LAWC_ENV=local was set explicitly (`Settings.demo_credentials_allowed`).
    """
    reason = demo_key_refusal(settings)
    if reason is not None:
        msg = f"the demo API key exists only where LAWC_ENV=local is set; here {reason}"
        raise PermissionError(msg)
    created = await session.scalar(
        pg_insert(ApiKey)
        .values(
            prefix=DEMO_PREFIX,
            key_sha256=hash_key(DEMO_API_KEY),
            owner=settings.demo_email,
            label=settings.demo_username,
        )
        .on_conflict_do_nothing()
        .returning(ApiKey.id)
    )
    row = await session.scalar(select(ApiKey).where(ApiKey.prefix == DEMO_PREFIX))
    if row is None:  # pragma: no cover - inserted above, or already there
        msg = "the demo key's row is missing right after seeding it"
        raise RuntimeError(msg)
    return DemoKey(
        created=created is not None, owner=row.owner, label=row.label, revoked_at=row.revoked_at
    )


# --- checking a request's key ------------------------------------------------------ #


@dataclass(frozen=True, slots=True)
class ApiCaller:
    """The key a request was accepted with, and its quota for the day."""

    key_id: int
    prefix: str
    owner: str
    label: str | None
    daily_quota: int


def _refuse(kind: ProblemType, detail: str, *, prefix: str | None = None) -> NoReturn:
    AUTH_FAILURES.labels(problem=kind.slug).inc()
    log.info("api key refused", extra={"problem": kind.slug, "key_prefix": prefix})
    challenge = f'Bearer realm="{REALM}"'
    if kind is not MISSING_API_KEY:
        challenge += ', error="invalid_token"'
    raise ProblemError(kind, detail, headers={"WWW-Authenticate": challenge})


_QUERY_KEY_NAMES = ("api_key", "apikey", "key", "access_token")


def _refuse_missing(request: Request, contact: str) -> NoReturn:
    in_query = next((name for name in _QUERY_KEY_NAMES if name in request.query_params), None)
    if in_query is not None:
        _refuse(
            MISSING_API_KEY,
            f"This request carries a key in its URL (the {in_query} parameter), which "
            f"{PRODUCT} never reads: URLs are written to logs. Treat that key as exposed "
            f"and ask {contact} for a new key, then send keys only in the Authorization "
            "header: `Authorization: Bearer <your key>`.",
        )
    if "x-api-key" in request.headers:
        _refuse(
            MISSING_API_KEY,
            f"This request sends its key in an X-API-Key header, which {PRODUCT} does not "
            "read. Send it in the Authorization header instead: "
            "`Authorization: Bearer <your key>`.",
        )
    _refuse(
        MISSING_API_KEY,
        f"This request has no API key, so {PRODUCT} cannot tell who is calling. Send "
        "your key in the Authorization header: `Authorization: Bearer <your key>`. "
        f"{PRODUCT} is in an invite-only beta: to get a key, ask {contact}.",
    )


async def _find_key(context: ApiContext, prefix: str) -> ApiKey | None:
    async with context.session_factory() as session:
        return await session.scalar(select(ApiKey).where(ApiKey.prefix == prefix))


async def require_api_key(
    request: Request,
    context: Annotated[ApiContext, Depends(api_context)],
    _scheme: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
) -> ApiCaller:
    """Accept the request's key or refuse the request with a 401 problem."""
    settings = context.settings
    contact = settings.api_access_contact
    header = request.headers.get("authorization")
    if header is None:
        _refuse_missing(request, contact)

    scheme, _, credentials = header.strip().partition(" ")
    token = credentials.strip()
    if scheme.lower() != "bearer" or not token:
        _refuse(
            INVALID_API_KEY,
            "The Authorization header does not hold a bearer token. Send your key as "
            "`Authorization: Bearer <your key>`: the word Bearer, one space, then the key.",
        )
    parsed = parse_key(token)
    if parsed is None:
        _refuse(
            INVALID_API_KEY,
            f"The bearer token is not a {PRODUCT} API key: a key starts with "
            f"`{KEY_START}` and is {KEY_LENGTH} characters long, letters, digits and "
            "underscores only. Check that you copied the whole key, with nothing before or "
            "after it.",
        )

    unknown = (
        f"{PRODUCT} does not recognise this API key. Check that you sent the whole key "
        "exactly as you received it. Keys are shown only once, so if yours is lost, ask "
        f"{contact} for a new key."
    )
    # The demo key's prefix is refused unless LAWC_ENV=local was set explicitly, before
    # the lookup, so a demo row in a restored local database opens nothing. Where it is
    # allowed, it is checked like any key: no row (not seeded yet) means unknown.
    if parsed.prefix == DEMO_PREFIX and not settings.demo_credentials_allowed:
        _refuse(INVALID_API_KEY, unknown, prefix=parsed.prefix)

    row = await _find_key(context, parsed.prefix)
    if row is None or not hmac.compare_digest(row.key_sha256, hash_key(token)):
        _refuse(INVALID_API_KEY, unknown, prefix=parsed.prefix)
    if row.revoked_at is not None:
        revoked_on = row.revoked_at.astimezone(UTC).date().isoformat()
        _refuse(
            REVOKED_API_KEY,
            f"This API key ({parsed}) was revoked on {revoked_on} and no longer works. Ask "
            f"{contact} for a new key.",
            prefix=parsed.prefix,
        )
    return ApiCaller(
        key_id=row.id,
        prefix=row.prefix,
        owner=row.owner,
        label=row.label,
        daily_quota=row.daily_quota or settings.api_default_daily_quota,
    )

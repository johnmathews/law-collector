"""`/app/api`: the subscriber web app's own API, behind a session cookie (docs/web-app.md).

Not part of the public `/v1` contract: `create_web_api` builds it as a FastAPI app of its
own, mounted at `/app/api` by `lawc.api.app.create_app`, with no OpenAPI description, so
`/v1/openapi.json` never lists it. It is JSON in and JSON out, errors are the API's
problem details, and every answer carries `Cache-Control: no-store`.

- `POST /session` signs in (email and password) and sets the `lawc_session` cookie:
  HttpOnly, SameSite=Strict, Path=/app, Secure unless `web_cookie_secure` is off.
  `GET /session` says who is signed in; `DELETE /session` signs out.
- `/keys`: the account's API keys: list, create (shown once), revoke, usage by day.
- `/watches`: the watches of the account's keys: list, create, delete.

Every unsafe request (POST, PUT, PATCH, DELETE) must come from the API's own origin, or
one in `web_allowed_origins`, when the browser sends an `Origin`; every one but the
sign-in must also send the session's CSRF token in `X-CSRF-Token`. Another account's key
or watch answers exactly like one that does not exist.
"""

import hmac
from datetime import date, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Path, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from lawc.accounts.service import SignInOutcome, authenticate, sweep_if_due
from lawc.accounts.sessions import (
    COOKIE_PATH,
    SESSION_COOKIE,
    ActiveSession,
    end_session,
    session_for,
    start_session,
)
from lawc.api.auth import ApiContext, api_context, create_key, list_keys, revoke_key
from lawc.api.errors import ProblemError, install_error_handlers, problem_type
from lawc.api.metering import usage_between, utc_day
from lawc.api.routes.watches import (
    UNKNOWN_WATCH,
    WATCH_LIMIT_REACHED,
    refuse_watch_request,
    signing_public_key,
    watch_out,
)
from lawc.api.schemas.common import invalid
from lawc.config import Settings
from lawc.db.models.accounts import Account
from lawc.db.models.api import PREFIX_PATTERN, ApiKey
from lawc.db.models.webhooks import Watch as WatchRow
from lawc.webhooks.schemas import Watch, WatchCreate
from lawc.webhooks.watches import (
    MAX_WATCHES_PER_KEY,
    WatchLimitError,
    WatchRequestError,
    check_watch_works,
    checked_spec,
    create_watch,
    delete_watch,
)

CSRF_HEADER = "X-CSRF-Token"
MAX_USAGE_DAYS = 90
MAX_POSITION = 2**63 - 1

SIGN_IN_FAILED = problem_type(
    "sign-in-failed",
    401,
    "Sign-in failed",
    "The email address or password is not right, or the account cannot sign in. The answer "
    "is the same in every case, so it does not tell whether an account exists.",
)
SIGN_IN_THROTTLED = problem_type(
    "sign-in-throttled",
    429,
    "Too many sign-in attempts",
    "Too many sign-in attempts failed for this email address or from this network, so "
    "sign-in is paused. The Retry-After header says in how many seconds to try again.",
)
NOT_SIGNED_IN = problem_type(
    "not-signed-in",
    401,
    "Not signed in",
    "The request has no valid session: it was never signed in, it signed out, or the "
    "session ended. Sign in again.",
)
CSRF_CHECK_FAILED = problem_type(
    "csrf-check-failed",
    403,
    "Request refused",
    "A request that changes something must come from the web app itself: from its own "
    "origin, with the session's CSRF token in the X-CSRF-Token header.",
)
UNKNOWN_KEY = problem_type(
    "unknown-key",
    404,
    "Unknown API key",
    "Your account has no API key with this prefix. GET /app/api/keys lists your keys.",
)
KEY_LIMIT_REACHED = problem_type(
    "key-limit-reached",
    409,
    "Key limit reached",
    "Your account has as many active API keys as it may. Revoke one you no longer use, "
    "then create the new one.",
)

FAILED_DETAIL = (
    "The email address or password is not right. Check both and try again; after several "
    "failed attempts, signing in is paused for a while."
)

Context = Annotated[ApiContext, Depends(api_context)]
Prefix = Annotated[
    str, Path(pattern=PREFIX_PATTERN, description="The key's prefix: 12 letters and digits.")
]
WatchId = Annotated[int, Path(alias="id", ge=1, le=MAX_POSITION)]

web_router = APIRouter()


# --- bodies ------------------------------------------------------------------------- #


class SignInBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: str = Field(min_length=1, max_length=320)
    password: str = Field(min_length=1, max_length=1024)


class AccountOut(BaseModel):
    email: str
    username: str | None
    display_name: str | None
    created_at: AwareDatetime


class LimitsOut(BaseModel):
    max_keys: int = Field(description="How many keys that are not revoked an account may hold.")


class SessionOut(BaseModel):
    account: AccountOut
    csrf_token: str = Field(description="Send it in X-CSRF-Token with every unsafe request.")
    expires_at: AwareDatetime
    limits: LimitsOut = Field(description="The account's limits, so the app can say them first.")


class KeyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    label: str | None = Field(default=None, max_length=100)


class KeyOut(BaseModel):
    prefix: str
    label: str | None
    created_at: AwareDatetime
    revoked_at: AwareDatetime | None
    last_used: date | None
    daily_quota: int


class KeyList(BaseModel):
    data: list[KeyOut]


class KeyCreated(BaseModel):
    key: str = Field(description="The whole key. It is shown only this once.")
    prefix: str
    label: str | None
    daily_quota: int


class DayOut(BaseModel):
    day: date
    requests: int
    throttled: int


class KeyUsage(BaseModel):
    prefix: str
    daily_quota: int
    days: list[DayOut]


class AppWatchCreate(WatchCreate):
    key_prefix: str = Field(pattern=PREFIX_PATTERN, description="The key the watch belongs to.")


class AppWatch(Watch):
    key_prefix: str = Field(description="The key the watch belongs to.")
    key_revoked: bool = Field(
        description="Whether that key is revoked; a revoked key's watches send nothing."
    )
    # `/v1/watches/{id}/deliveries` needs the API key, which the web app never holds.
    deliveries_url: str = Field(default="", exclude=True)


class AppWatchList(BaseModel):
    data: list[AppWatch]


# --- the request's origin, session and CSRF token ---------------------------------- #


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def client_ip(request: Request, settings: Settings) -> str:
    """The caller's address: the first entry of `LAWC_WEB_CLIENT_IP_HEADER` when that is set
    and the request carries it, else the socket's peer. Unset, the header is ignored,
    because any client can send it."""
    if settings.web_client_ip_header:
        forwarded = request.headers.get(settings.web_client_ip_header, "")
        first = forwarded.split(",")[0].strip()
        if first:
            return first
    return request.client.host if request.client else "unknown"


def check_origin(request: Request, settings: Settings) -> None:
    """Refuse a request a browser sent from another origin (403 `csrf-check-failed`).

    The API's own origin is its host over https, also when the request arrived over http
    (TLS may end at a proxy in front of it, as the Cloudflare tunnel does). Its host over
    plain http counts only with `LAWC_ENV=local`, whose stack serves http; elsewhere an
    http origin passes only if `web_allowed_origins` names it (production refuses those).
    """
    origin = request.headers.get("origin")
    if origin is None:
        if request.headers.get("sec-fetch-site", "").lower() in {"cross-site", "same-site"}:
            raise ProblemError(
                CSRF_CHECK_FAILED,
                "The browser marked this request as sent from another site, and the web "
                "app accepts changes only from its own origin.",
            )
        return
    origin = origin.lower()
    host = request.url.netloc.lower()
    own = {f"https://{host}"}
    if settings.env == "local":
        own.add(f"http://{host}")
    if origin in own or origin in settings.web_allowed_origin_set:
        return
    raise ProblemError(
        CSRF_CHECK_FAILED,
        f"This request came from the origin {origin[:100]!r}, and the web app accepts changes "
        "only from its own origin. Use the web app at /app.",
    )


async def current_session(request: Request, context: Context) -> ActiveSession:
    """The signed-in session of the request's cookie, or a 401 `not-signed-in`."""
    token = request.cookies.get(SESSION_COOKIE)
    active = None
    if token:
        async with context.session_factory.begin() as session:
            active = await session_for(
                session, token, settings=context.settings, now=context.clock()
            )
    if active is None:
        raise ProblemError(
            NOT_SIGNED_IN,
            "You are not signed in, or your session ended. Sign in again at /app.",
        )
    return active


Reader = Annotated[ActiveSession, Depends(current_session)]


def writer(request: Request, context: Context, active: Reader) -> ActiveSession:
    """The signed-in session of an unsafe request that passed the Origin and CSRF checks."""
    check_origin(request, context.settings)
    sent = request.headers.get(CSRF_HEADER, "")
    if not sent or not hmac.compare_digest(sent.encode(), active.csrf_token.encode()):
        raise ProblemError(
            CSRF_CHECK_FAILED,
            f"This request did not send the session's CSRF token in the {CSRF_HEADER} header. "
            "The web app sends it with every change; reload the web app and try again.",
        )
    return active


Writer = Annotated[ActiveSession, Depends(writer)]


def webhooks_ready(context: Context, _active: Reader) -> str:
    """The server's public key, or `503 webhooks-unavailable`; checked after the session,
    so a caller who is not signed in learns nothing about the server's set-up."""
    return signing_public_key(context.settings)


PublicKey = Annotated[str, Depends(webhooks_ready)]


# --- the session ------------------------------------------------------------------- #


def _limits_out(settings: Settings) -> LimitsOut:
    return LimitsOut(max_keys=settings.account_max_keys)


def _account_out(account: Account | ActiveSession) -> AccountOut:
    return AccountOut(
        email=account.email,
        username=account.username,
        display_name=account.display_name,
        created_at=account.created_at,
    )


@web_router.post("/session")
async def sign_in(
    body: SignInBody, request: Request, response: Response, context: Context
) -> SessionOut:
    """Sign in with email and password; sets the session cookie."""
    settings = context.settings
    check_origin(request, settings)
    now = context.clock()
    result = await authenticate(
        context.session_factory,
        email=body.email,
        password=body.password,
        client_ip=client_ip(request, settings),
        now=now,
        settings=settings,
    )
    account = result.account if result.outcome is SignInOutcome.SIGNED_IN else None
    started = None
    if account is not None:
        async with context.session_factory.begin() as session:
            old = request.cookies.get(SESSION_COOKIE)
            if old:
                await end_session(session, old, now=now)
            started = await start_session(
                session,
                account_id=account.id,
                settings=settings,
                now=now,
                user_agent=request.headers.get("user-agent"),
            )
    await sweep_if_due(context.session_factory, now=now, settings=settings)
    if result.outcome is SignInOutcome.THROTTLED:
        wait = result.retry_after or 1
        raise ProblemError(
            SIGN_IN_THROTTLED,
            "Too many sign-in attempts failed for this email address or from this network. "
            f"Try again in {_plural(wait, 'second')} (the Retry-After header).",
            headers={"Retry-After": str(wait)},
        )
    if account is None or started is None:
        raise ProblemError(SIGN_IN_FAILED, FAILED_DETAIL)
    response.set_cookie(
        SESSION_COOKIE,
        started.token,
        max_age=settings.web_session_max_age_hours * 3600,
        path=COOKIE_PATH,
        secure=settings.web_cookie_secure,
        httponly=True,
        samesite="strict",
    )
    return SessionOut(
        account=_account_out(account),
        csrf_token=started.csrf_token,
        expires_at=started.expires_at,
        limits=_limits_out(settings),
    )


@web_router.get("/session")
async def get_session(active: Reader, context: Context) -> SessionOut:
    """Who is signed in, the session's CSRF token and the account's limits."""
    return SessionOut(
        account=_account_out(active),
        csrf_token=active.csrf_token,
        expires_at=active.expires_at,
        limits=_limits_out(context.settings),
    )


@web_router.delete("/session", status_code=204, response_class=Response)
async def sign_out(request: Request, context: Context) -> Response:
    """Sign out: the session ends and the cookie is cleared.

    A live session must send its CSRF token, as any change does. Without one (no cookie,
    or the session expired or went idle) there is nothing to end, and the answer is the
    same 204 with the cookie cleared, so a stale browser tab can always sign out.
    """
    check_origin(request, context.settings)
    token = request.cookies.get(SESSION_COOKIE, "")
    async with context.session_factory.begin() as session:
        active = (
            await session_for(session, token, settings=context.settings, now=context.clock())
            if token
            else None
        )
        if active is not None:
            writer(request, context, active)
            await end_session(session, token, now=context.clock())
    response = Response(status_code=204)
    response.delete_cookie(
        SESSION_COOKIE,
        path=COOKIE_PATH,
        secure=context.settings.web_cookie_secure,
        httponly=True,
        samesite="strict",
    )
    return response


# --- keys --------------------------------------------------------------------------- #


def _unknown_key(prefix: str) -> ProblemError:
    return ProblemError(
        UNKNOWN_KEY,
        f"Your account has no API key with the prefix {prefix}. GET /app/api/keys lists your keys.",
    )


async def _own_key(context: ApiContext, account_id: int, prefix: str) -> ApiKey:
    async with context.session_factory() as session:
        key = await session.scalar(
            select(ApiKey).where(ApiKey.prefix == prefix, ApiKey.account_id == account_id)
        )
    if key is None:
        raise _unknown_key(prefix)
    return key


@web_router.get("/keys")
async def get_keys(active: Reader, context: Context) -> KeyList:
    """The account's API keys, oldest first, revoked ones included."""
    default = context.settings.api_default_daily_quota
    async with context.session_factory() as session:
        keys = await list_keys(session, account_id=active.account_id)
    return KeyList(
        data=[
            KeyOut(
                prefix=key.prefix,
                label=key.label,
                created_at=key.created_at,
                revoked_at=key.revoked_at,
                last_used=key.last_used,
                daily_quota=key.daily_quota or default,
            )
            for key in keys
        ]
    )


@web_router.post("/keys", status_code=201)
async def post_key(body: KeyCreate, active: Writer, context: Context) -> KeyCreated:
    """Create an API key for the account. The whole key is in this answer only."""
    limit = context.settings.account_max_keys
    async with context.session_factory.begin() as session:
        # The account's row is locked, so two requests cannot both take the last place.
        await session.execute(
            select(Account.id).where(Account.id == active.account_id).with_for_update()
        )
        held = await session.scalar(
            select(func.count())
            .select_from(ApiKey)
            .where(ApiKey.account_id == active.account_id, ApiKey.revoked_at.is_(None))
        )
        if (held or 0) >= limit:
            raise ProblemError(
                KEY_LIMIT_REACHED,
                f"Your account already has {_plural(limit, 'active API key')}, the most it "
                "may have. Revoke one you no longer use, then create the new one.",
            )
        issued = await create_key(
            session, owner=active.email, label=body.label, account_id=active.account_id
        )
    return KeyCreated(
        key=issued.key,
        prefix=issued.prefix,
        label=issued.label,
        daily_quota=issued.daily_quota or context.settings.api_default_daily_quota,
    )


@web_router.delete("/keys/{prefix}", status_code=204, response_class=Response)
async def delete_key(prefix: Prefix, active: Writer, context: Context) -> Response:
    """Revoke one of the account's keys at once. Revoking a revoked key changes nothing."""
    async with context.session_factory.begin() as session:
        owned = await session.scalar(
            select(ApiKey.id)
            .where(ApiKey.prefix == prefix, ApiKey.account_id == active.account_id)
            .with_for_update()
        )
        if owned is None:
            raise _unknown_key(prefix)
        await revoke_key(session, prefix)
    return Response(status_code=204)


@web_router.get("/keys/{prefix}/usage")
async def get_key_usage(
    prefix: Prefix,
    active: Reader,
    context: Context,
    days: Annotated[int, Query(ge=1, le=MAX_USAGE_DAYS)] = 30,
) -> KeyUsage:
    """The key's counted and throttled requests on each of the last `days` UTC days."""
    key = await _own_key(context, active.account_id, prefix)
    last = utc_day(context.clock())
    first = last - timedelta(days=days - 1)
    counts = await usage_between(context.session_factory, key.id, first, last)
    return KeyUsage(
        prefix=key.prefix,
        daily_quota=key.daily_quota or context.settings.api_default_daily_quota,
        days=[DayOut(day=c.day, requests=c.requests, throttled=c.throttled) for c in counts],
    )


# --- watches ------------------------------------------------------------------------ #


def _app_watch(row: WatchRow, key: ApiKey, public_key: str) -> AppWatch:
    return AppWatch(
        **watch_out(row, public_key).model_dump(),
        key_prefix=key.prefix,
        key_revoked=key.revoked_at is not None,
    )


@web_router.get("/watches")
async def get_watches(active: Reader, context: Context, public_key: PublicKey) -> AppWatchList:
    """The watches of every key of the account, oldest first, each with its key."""
    async with context.session_factory() as session:
        rows = await session.execute(
            select(WatchRow, ApiKey)
            .join(ApiKey, ApiKey.id == WatchRow.api_key_id)
            .where(ApiKey.account_id == active.account_id, WatchRow.deleted_at.is_(None))
            .order_by(WatchRow.id)
        )
        watches = [_app_watch(row, key, public_key) for row, key in rows]
    return AppWatchList(data=watches)


@web_router.post("/watches", status_code=201)
async def post_watch(
    body: AppWatchCreate, active: Writer, context: Context, public_key: PublicKey
) -> AppWatch:
    """Create a watch on one of the account's active keys, checked as `POST /v1/watches`
    checks it."""
    try:
        spec = checked_spec(body, settings=context.settings, registry=context.registry)
    except WatchRequestError as error:
        refuse_watch_request(error)
    async with context.session_factory.begin() as session:
        key = await session.scalar(
            select(ApiKey).where(
                ApiKey.prefix == body.key_prefix, ApiKey.account_id == active.account_id
            )
        )
        if key is None:
            raise _unknown_key(body.key_prefix)
        if key.revoked_at is not None:
            invalid(
                "body.key_prefix",
                "is a revoked key",
                f"The key {body.key_prefix} is revoked, so it cannot own a new watch. Choose "
                "one of your active keys.",
            )
        try:
            await check_watch_works(session, spec)
        except WatchRequestError as error:
            refuse_watch_request(error)
        try:
            row = await create_watch(session, api_key_id=key.id, spec=spec)
        except WatchLimitError:
            raise ProblemError(
                WATCH_LIMIT_REACHED,
                f"The key {key.prefix} already has {MAX_WATCHES_PER_KEY} watches, the most a "
                "key may have. Delete one you no longer need, or use another key.",
            ) from None
        return _app_watch(row, key, public_key)


@web_router.delete("/watches/{id}", status_code=204, response_class=Response)
async def delete_app_watch(
    watch_id: WatchId, active: Writer, context: Context, _public_key: PublicKey
) -> Response:
    """Delete a watch of one of the account's keys; its pending deliveries are cancelled."""
    async with context.session_factory.begin() as session:
        key_id = await session.scalar(
            select(WatchRow.api_key_id)
            .join(ApiKey, ApiKey.id == WatchRow.api_key_id)
            .where(
                WatchRow.id == watch_id,
                ApiKey.account_id == active.account_id,
                WatchRow.deleted_at.is_(None),
            )
        )
        deleted = key_id is not None and await delete_watch(
            session, key_id, watch_id, now=context.clock()
        )
    if not deleted:
        raise ProblemError(
            UNKNOWN_WATCH,
            f"Your account has no watch {watch_id}. GET /app/api/watches lists your watches.",
        )
    return Response(status_code=204)


# --- the app ------------------------------------------------------------------------ #


class NoStore:
    """Adds `Cache-Control: no-store` to every response, errors included; with `prefix`,
    only to responses for that path and the paths under it.

    The main app installs it outside the body limit for `/app/api`, so answers made before
    the web API runs (that limit's 413) are not cached either.
    """

    def __init__(self, app: ASGIApp, prefix: str = "") -> None:
        self.app = app
        self.prefix = prefix.rstrip("/")

    def _applies(self, scope: Scope) -> bool:
        if not self.prefix:
            return True
        path: str = scope.get("path", "")
        return path == self.prefix or path.startswith(self.prefix + "/")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not self._applies(scope):
            await self.app(scope, receive, send)
            return

        async def send_no_store(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        await self.app(scope, receive, send_no_store)


def create_web_api(context: ApiContext) -> ASGIApp:
    """The `/app/api` app: its own FastAPI, sharing the API's context, with no OpenAPI."""
    api = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    api.state.lawc = context
    install_error_handlers(api)
    api.include_router(web_router)
    return NoStore(api)

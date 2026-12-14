"""Daily quotas, the `api_usage` count and the rate-limit headers (docs/api.md §4).

Each key may make `daily_quota` counted requests per UTC day. `admit`, the dependency of
every metered route, counts the request with one atomic upsert and refuses it with a
429 `quota-exceeded` problem (and `Retry-After`) once the quota is used up; a refused
request is counted in `throttled`, never toward the quota. `authenticated` checks the
key without counting, for `/v1/usage`.

Both leave the key's `RateLimit` in the request's state, and `RateLimitHeaders` (an ASGI
middleware) adds `RateLimit-Limit`, `RateLimit-Remaining` and `RateLimit-Reset`
(draft-ietf-httpapi-ratelimit-headers-06) to whatever response the request ends with:
a 200, a 404 from an endpoint, a 422, or the 429 itself. A 500 is answered outside the
middleware, so `lawc.api.errors` adds them to it from the same state.

Routes join `/v1` through `metered_router()` (counted) or `unmetered_router()`.
"""

import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from prometheus_client import Counter
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from lawc.api.auth import ApiCaller, ApiContext, api_context, require_api_key
from lawc.api.errors import RATE_LIMIT_STATE_KEY, ProblemError, problem_responses, problem_type
from lawc.db.models.api import ApiUsage

log = logging.getLogger("lawc.api")

V1 = "/v1"
STATE_KEY = RATE_LIMIT_STATE_KEY

REQUESTS = Counter(
    "lawc_api_requests",
    "API requests made with an accepted key: served within the quota, or throttled.",
    ["outcome"],
)

QUOTA_EXCEEDED = problem_type(
    "quota-exceeded",
    429,
    "Daily quota used up",
    "The API key has made all the requests its daily quota allows. The quota resets at "
    "00:00 UTC; the Retry-After header says in how many seconds. Refused requests do not "
    "count toward the quota.",
)


# --- the clock ---------------------------------------------------------------------- #


def utc_day(now: datetime) -> date:
    """The UTC day `now` falls on: the day a request is counted against."""
    return now.astimezone(UTC).date()


def seconds_until_reset(now: datetime) -> int:
    """Whole seconds from `now` until the next 00:00 UTC, at least 1."""
    midnight = datetime.combine(utc_day(now) + timedelta(days=1), time(), tzinfo=UTC)
    return max(1, math.ceil((midnight - now).total_seconds()))


def reset_at(now: datetime) -> datetime:
    """The next 00:00 UTC after `now`."""
    return datetime.combine(utc_day(now) + timedelta(days=1), time(), tzinfo=UTC)


# --- the count ---------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class RateLimit:
    """A key's quota as the rate-limit headers state it."""

    limit: int
    remaining: int
    reset: int

    def headers(self) -> dict[str, str]:
        """The three headers of draft-ietf-httpapi-ratelimit-headers-06."""
        return {
            "RateLimit-Limit": str(self.limit),
            "RateLimit-Remaining": str(self.remaining),
            "RateLimit-Reset": str(self.reset),
        }

    @classmethod
    def of(cls, *, quota: int, used: int, now: datetime) -> "RateLimit":
        return cls(limit=quota, remaining=max(0, quota - used), reset=seconds_until_reset(now))


@dataclass(frozen=True, slots=True)
class Admission:
    """Whether a request was admitted, and how many requests the key has counted today."""

    admitted: bool
    used: int

    def rate_limit(self, *, quota: int, now: datetime) -> RateLimit:
        return RateLimit.of(quota=quota, used=self.used, now=now)


async def record_request(
    session_factory: async_sessionmaker[AsyncSession], key_id: int, *, quota: int, now: datetime
) -> Admission:
    """Count one request of `key_id` on `now`'s UTC day, if the quota allows it.

    One upsert, in its own transaction: Postgres locks the day's row, so however many
    requests arrive at once, exactly `quota` are admitted. A refused request adds one to
    `throttled` instead.
    """
    day = utc_day(now)
    async with session_factory.begin() as session:
        counted = await session.scalar(
            pg_insert(ApiUsage)
            .values(api_key_id=key_id, day=day, requests=1)
            .on_conflict_do_update(
                index_elements=[ApiUsage.api_key_id, ApiUsage.day],
                set_={"requests": ApiUsage.requests + 1},
                where=ApiUsage.requests < quota,
            )
            .returning(ApiUsage.requests)
        )
        if counted is not None:
            return Admission(admitted=True, used=counted)
        used = await session.scalar(
            update(ApiUsage)
            .where(ApiUsage.api_key_id == key_id, ApiUsage.day == day)
            .values(throttled=ApiUsage.throttled + 1)
            .returning(ApiUsage.requests)
        )
    return Admission(admitted=False, used=used or 0)


@dataclass(frozen=True, slots=True)
class DayUsage:
    """One UTC day of one key."""

    day: date
    requests: int
    throttled: int


async def usage_between(
    session_factory: async_sessionmaker[AsyncSession], key_id: int, first: date, last: date
) -> list[DayUsage]:
    """Every day from `first` to `last` (inclusive), oldest first; zero for a quiet day."""
    async with session_factory() as session:
        rows = await session.execute(
            select(ApiUsage.day, ApiUsage.requests, ApiUsage.throttled).where(
                ApiUsage.api_key_id == key_id, ApiUsage.day.between(first, last)
            )
        )
        found = {day: (requests, throttled) for day, requests, throttled in rows}
    days = (last - first).days + 1
    return [
        DayUsage(day, *found.get(day, (0, 0)))
        for day in (first + timedelta(days=offset) for offset in range(days))
    ]


# --- the dependencies -------------------------------------------------------------- #


def _remember(request: Request, rate_limit: RateLimit) -> None:
    setattr(request.state, STATE_KEY, rate_limit)


def _plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


async def admit(
    request: Request,
    caller: Annotated[ApiCaller, Depends(require_api_key)],
    context: Annotated[ApiContext, Depends(api_context)],
) -> ApiCaller:
    """Count the request against the caller's daily quota, or refuse it with a 429."""
    now = context.clock()
    quota = caller.daily_quota
    admission = await record_request(context.session_factory, caller.key_id, quota=quota, now=now)
    rate_limit = admission.rate_limit(quota=quota, now=now)
    _remember(request, rate_limit)
    if admission.admitted:
        REQUESTS.labels(outcome="served").inc()
        return caller
    REQUESTS.labels(outcome="throttled").inc()
    log.info("api quota used up", extra={"key_prefix": caller.prefix, "quota": quota})
    raise ProblemError(
        QUOTA_EXCEEDED,
        f"This API key (lawc_{caller.prefix}_...) has used all "
        f"{_plural(quota, 'request')} of its daily quota for {utc_day(now).isoformat()} "
        f"(UTC). The quota resets at 00:00 UTC, in {rate_limit.reset} seconds (the "
        "Retry-After header); requests refused until then do not count. To raise the "
        f"quota, ask {context.settings.api_access_contact}.",
        headers={"Retry-After": str(rate_limit.reset)},
    )


async def authenticated(
    request: Request,
    caller: Annotated[ApiCaller, Depends(require_api_key)],
    context: Annotated[ApiContext, Depends(api_context)],
) -> ApiCaller:
    """Accept the caller's key without counting the request (for `/v1/usage`)."""
    now = context.clock()
    today = utc_day(now)
    [usage] = await usage_between(context.session_factory, caller.key_id, today, today)
    _remember(request, RateLimit.of(quota=caller.daily_quota, used=usage.requests, now=now))
    return caller


def _router(dependency: Any, statuses: tuple[int, ...], kwargs: dict[str, Any]) -> APIRouter:
    responses: Mapping[int | str, dict[str, Any]] = kwargs.pop("responses", {})
    return APIRouter(
        prefix=V1,
        dependencies=[Depends(dependency)],
        responses={**problem_responses(*statuses), **responses},
        **kwargs,
    )


def metered_router(**kwargs: Any) -> APIRouter:
    """A router under `/v1` whose routes need a key and count against its quota.

    Every `/v1` data route belongs on one; a test fails for a `/v1` route without the
    key check, or one other than `/v1/usage` that is not counted.
    """
    return _router(admit, (401, 429, 503), kwargs)


def unmetered_router(**kwargs: Any) -> APIRouter:
    """A router under `/v1` whose routes need a key but are not counted: `/v1/usage` only."""
    return _router(authenticated, (401, 503), kwargs)


# --- the headers --------------------------------------------------------------------- #


class RateLimitHeaders:
    """Adds the key's rate-limit headers to the response of any request that set them."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                rate_limit = (scope.get("state") or {}).get(STATE_KEY)
                if isinstance(rate_limit, RateLimit):
                    headers = MutableHeaders(scope=message)
                    for name, value in rate_limit.headers().items():
                        headers[name] = value
            await send(message)

        await self.app(scope, receive, send_with_headers)

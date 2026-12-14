"""Quotas, usage rows and rate-limit headers.

Acceptance (W13): exceeding the quota gets a 429 with `Retry-After`; usage rows count
requests per key per day. The count is atomic: concurrent requests never admit more
than the quota.
"""

import asyncio
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.api.metering import (
    RateLimit,
    metered_router,
    record_request,
    seconds_until_reset,
    utc_day,
)
from lawc.db.models.api import ApiUsage

if TYPE_CHECKING:
    from tests.api.conftest import FrozenClock, IssueKey, MakeClient

TODAY = date(2026, 12, 14)
SEVEN_HOURS = 7 * 3600


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


async def _usage(sessions: async_sessionmaker[AsyncSession]) -> list[tuple[int, date, int, int]]:
    async with sessions() as session:
        rows = (
            await session.scalars(select(ApiUsage).order_by(ApiUsage.api_key_id, ApiUsage.day))
        ).all()
    return [(row.api_key_id, row.day, row.requests, row.throttled) for row in rows]


# --- the clock -------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("moment", "seconds"),
    [
        (datetime(2026, 12, 14, 17, 0, tzinfo=UTC), SEVEN_HOURS),
        (datetime(2026, 12, 14, 0, 0, tzinfo=UTC), 86400),
        (datetime(2026, 12, 14, 23, 59, 59, 500000, tzinfo=UTC), 1),
        # Amsterdam time is converted: 01:30 CET is 00:30 UTC.
        (datetime.fromisoformat("2026-12-15T01:30:00+01:00"), 86400 - 1800),
    ],
)
def test_the_quota_resets_at_midnight_utc(moment: datetime, seconds: int) -> None:
    assert seconds_until_reset(moment) == seconds


def test_the_day_is_the_utc_day() -> None:
    assert utc_day(datetime.fromisoformat("2026-12-15T00:30:00+01:00")) == TODAY


def test_rate_limit_headers_follow_draft_06() -> None:
    assert RateLimit(limit=10, remaining=3, reset=60).headers() == {
        "RateLimit-Limit": "10",
        "RateLimit-Remaining": "3",
        "RateLimit-Reset": "60",
    }


# --- through the API ------------------------------------------------------------------- #


async def test_each_admitted_request_carries_the_rate_limit_headers(
    client: TestClient, issue_key: "IssueKey"
) -> None:
    issued = await issue_key(daily_quota=5)
    for remaining in (4, 3):
        response = client.get("/v1/sources", headers=bearer(issued.key))
        assert response.status_code == 200
        assert response.headers["ratelimit-limit"] == "5"
        assert response.headers["ratelimit-remaining"] == str(remaining)
        assert response.headers["ratelimit-reset"] == str(SEVEN_HOURS)
        assert "retry-after" not in response.headers


async def test_exceeding_the_quota_gets_a_429_with_retry_after(
    client: TestClient, issue_key: "IssueKey", sessions: async_sessionmaker[AsyncSession]
) -> None:
    issued = await issue_key(daily_quota=2)
    for _ in range(2):
        assert client.get("/v1/sources", headers=bearer(issued.key)).status_code == 200

    response = client.get("/v1/sources", headers=bearer(issued.key))
    assert response.status_code == 429
    assert response.headers["content-type"] == "application/problem+json"
    assert response.headers["retry-after"] == str(SEVEN_HOURS)
    assert response.headers["ratelimit-limit"] == "2"
    assert response.headers["ratelimit-remaining"] == "0"
    assert response.headers["ratelimit-reset"] == str(SEVEN_HOURS)
    body = response.json()
    assert body["type"] == "/problems/quota-exceeded"
    assert body["status"] == 429
    detail = body["detail"]
    assert "2 requests" in detail
    assert "2026-12-14" in detail
    assert "00:00 UTC" in detail
    assert f"{SEVEN_HOURS} seconds" in detail
    assert issued.prefix in detail

    # A refused request counts as throttled, never toward the quota.
    client.get("/v1/sources", headers=bearer(issued.key))
    assert await _usage(sessions) == [(issued.key_id, TODAY, 2, 2)]


async def test_usage_rows_count_requests_per_key_per_day(
    client: TestClient,
    issue_key: "IssueKey",
    sessions: async_sessionmaker[AsyncSession],
    clock: "FrozenClock",
) -> None:
    first = await issue_key(owner="ana@example.com")
    second = await issue_key(owner="bo@example.com")
    for _ in range(3):
        client.get("/v1/sources", headers=bearer(first.key))
    client.get("/v1/jurisdictions", headers=bearer(second.key))

    clock.now += timedelta(hours=8)  # 01:00 UTC on the next day
    client.get("/v1/sources", headers=bearer(first.key))

    assert await _usage(sessions) == [
        (first.key_id, TODAY, 3, 0),
        (first.key_id, TODAY + timedelta(days=1), 1, 0),
        (second.key_id, TODAY, 1, 0),
    ]


async def test_a_new_day_restores_the_quota(
    client: TestClient, issue_key: "IssueKey", clock: "FrozenClock"
) -> None:
    issued = await issue_key(daily_quota=1)
    assert client.get("/v1/sources", headers=bearer(issued.key)).status_code == 200
    assert client.get("/v1/sources", headers=bearer(issued.key)).status_code == 429
    clock.now = datetime(2026, 12, 15, 0, 0, tzinfo=UTC)
    response = client.get("/v1/sources", headers=bearer(issued.key))
    assert response.status_code == 200
    assert response.headers["ratelimit-reset"] == "86400"


async def test_the_default_quota_comes_from_the_settings(
    make_client: "MakeClient", issue_key: "IssueKey"
) -> None:
    client = make_client(api_default_daily_quota=1)
    issued = await issue_key()  # no quota of its own
    assert client.get("/v1/sources", headers=bearer(issued.key)).headers["ratelimit-limit"] == "1"
    assert client.get("/v1/sources", headers=bearer(issued.key)).status_code == 429


async def test_requests_after_admission_count_and_carry_the_headers(
    client: TestClient, issue_key: "IssueKey", sessions: async_sessionmaker[AsyncSession]
) -> None:
    issued = await issue_key(daily_quota=10)
    unknown = client.get("/v1/sources/no_such_source/status", headers=bearer(issued.key))
    invalid = client.get("/v1/usage", params={"days": 0}, headers=bearer(issued.key))
    no_route = client.get("/v1/nothing-here", headers=bearer(issued.key))
    assert unknown.status_code == 404
    assert unknown.headers["ratelimit-remaining"] == "9"
    assert invalid.status_code == 422
    assert invalid.headers["ratelimit-limit"] == "10"
    # No route matched, so no key was read: a 404 for an unknown path is not counted.
    assert no_route.status_code == 404
    assert "ratelimit-limit" not in no_route.headers
    assert await _usage(sessions) == [(issued.key_id, TODAY, 1, 0)]


async def test_a_500_after_admission_counts_and_carries_the_headers(
    make_client: "MakeClient", issue_key: "IssueKey", sessions: async_sessionmaker[AsyncSession]
) -> None:
    # Starlette answers an unexpected error from its outermost middleware, outside
    # RateLimitHeaders, so the 500 handler adds the headers itself.
    client = make_client(raise_server_exceptions=False)
    router = metered_router()

    @router.get("/boom")
    def boom() -> None:
        msg = "an endpoint failed after the key was counted"
        raise RuntimeError(msg)

    client.app.include_router(router)  # type: ignore[attr-defined]
    issued = await issue_key(daily_quota=10)
    response = client.get("/v1/boom", headers=bearer(issued.key))
    assert response.status_code == 500
    assert response.json()["type"] == "/problems/internal-error"
    assert response.headers["ratelimit-limit"] == "10"
    assert response.headers["ratelimit-remaining"] == "9"
    assert response.headers["ratelimit-reset"] == str(SEVEN_HOURS)
    assert await _usage(sessions) == [(issued.key_id, TODAY, 1, 0)]

    # A 500 before any key was read carries none.
    @client.app.get("/boom")  # type: ignore[attr-defined, untyped-decorator]
    def unkeyed_boom() -> None:
        msg = "an endpoint without a key failed"
        raise RuntimeError(msg)

    unkeyed = client.get("/boom")
    assert unkeyed.status_code == 500
    assert "ratelimit-limit" not in unkeyed.headers


async def test_refused_keys_are_not_counted(
    client: TestClient, sessions: async_sessionmaker[AsyncSession]
) -> None:
    client.get("/v1/sources")
    client.get("/v1/sources", headers=bearer("lawc_abcdefabcdef_" + "A" * 43))
    assert await _usage(sessions) == []


# --- /v1/usage ---------------------------------------------------------------------- #


async def test_usage_reports_the_quota_and_each_day_and_is_not_counted(
    client: TestClient, issue_key: "IssueKey", clock: "FrozenClock"
) -> None:
    issued = await issue_key(owner="ana@example.com", label="ci", daily_quota=3)
    clock.now -= timedelta(days=2)
    client.get("/v1/sources", headers=bearer(issued.key))
    clock.now += timedelta(days=2)
    for _ in range(4):
        client.get("/v1/sources", headers=bearer(issued.key))

    response = client.get("/v1/usage", params={"days": 3}, headers=bearer(issued.key))
    assert response.status_code == 200, response.text
    assert response.headers["ratelimit-remaining"] == "0"
    assert response.json() == {
        "key": {"prefix": issued.prefix, "owner": "ana@example.com", "label": "ci"},
        "quota": {
            "requests_per_day": 3,
            "used_today": 3,
            "remaining_today": 0,
            "resets_at": "2026-12-15T00:00:00Z",
        },
        "days": [
            {"date": "2026-12-12", "requests": 1, "throttled": 0},
            {"date": "2026-12-13", "requests": 0, "throttled": 0},
            {"date": "2026-12-14", "requests": 3, "throttled": 1},
        ],
    }
    # Asking again changes nothing: /v1/usage is not counted, even over quota.
    again = client.get("/v1/usage", params={"days": 3}, headers=bearer(issued.key))
    assert again.json() == response.json()


async def test_usage_defaults_to_30_days_and_refuses_a_bad_window(
    client: TestClient, issue_key: "IssueKey"
) -> None:
    issued = await issue_key()
    days = client.get("/v1/usage", headers=bearer(issued.key)).json()["days"]
    assert len(days) == 30
    assert days[-1]["date"] == "2026-12-14"
    for bad in (0, 367, "x"):
        response = client.get("/v1/usage", params={"days": bad}, headers=bearer(issued.key))
        assert response.status_code == 422
        assert response.json()["type"] == "/problems/invalid-request"


def test_usage_needs_a_key(client: TestClient) -> None:
    assert client.get("/v1/usage").status_code == 401


# --- the count itself ----------------------------------------------------------------- #


async def test_concurrent_requests_never_pass_the_quota(
    sessions: async_sessionmaker[AsyncSession], issue_key: "IssueKey"
) -> None:
    issued = await issue_key()
    now = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    results = await asyncio.gather(
        *(record_request(sessions, issued.key_id, quota=7, now=now) for _ in range(20))
    )
    admitted = [result for result in results if result.admitted]
    assert len(admitted) == 7
    assert sorted(result.used for result in admitted) == list(range(1, 8))
    assert all(result.used == 7 for result in results if not result.admitted)
    assert await _usage(sessions) == [(issued.key_id, TODAY, 7, 13)]


async def test_a_lowered_quota_refuses_at_once_and_reports_nothing_left(
    sessions: async_sessionmaker[AsyncSession], issue_key: "IssueKey"
) -> None:
    issued = await issue_key()
    now = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    for _ in range(5):
        await record_request(sessions, issued.key_id, quota=10, now=now)
    result = await record_request(sessions, issued.key_id, quota=3, now=now)
    assert not result.admitted
    assert result.rate_limit(quota=3, now=now) == RateLimit(limit=3, remaining=0, reset=43200)

"""`/app/api`: sign-in, the session cookie, CSRF, and an account's keys and watches."""

import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.accounts.sessions import SESSION_COOKIE
from lawc.api.app import create_app
from lawc.api.auth import create_key
from lawc.config import Settings
from lawc.db.models.api import ApiKey

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.accounts.conftest import Browser, FrozenClock, MakeAccount, SignIn
    from tests.api.conftest import IssueKey

ORIGIN = "https://testserver"
PASSWORD = "correct horse battery"
URL = "https://hooks.example.com/law"
NOW_UTC = datetime(2026, 12, 14, 17, 0, tzinfo=UTC)


def unsafe(csrf: str) -> dict[str, str]:
    return {"Origin": ORIGIN, "X-CSRF-Token": csrf}


def problem(response: Any, status: int, slug: str) -> dict[str, Any]:
    assert response.status_code == status, response.text
    assert response.headers["content-type"] == "application/problem+json"
    body: dict[str, Any] = response.json()
    assert body["type"] == f"/problems/{slug}"
    return body


def sign_in(client: TestClient, email: str = "ana@example.com", password: str = PASSWORD) -> Any:
    return client.post(
        "/app/api/session",
        json={"email": email, "password": password},
        headers={"Origin": ORIGIN},
    )


def set_cookie(response: Any) -> dict[str, str]:
    """The Set-Cookie header's attributes, lowercased names; the cookie itself as `value`."""
    [header] = response.headers.get_list("set-cookie")
    first, *attributes = (part.strip() for part in header.split(";"))
    name, _, value = first.partition("=")
    assert name == SESSION_COOKIE
    parsed = {"value": value}
    for attribute in attributes:
        key, _, setting = attribute.partition("=")
        parsed[key.lower()] = setting
    return parsed


# --- signing in and out ----------------------------------------------------------------- #


async def test_signing_in_sets_a_strict_http_only_cookie_and_returns_the_csrf_token(
    browser: "Browser", make_account: "MakeAccount", make_settings: "Callable[..., Settings]"
) -> None:
    await make_account(username="ana", display_name="Ana")
    client = browser()
    response = sign_in(client, "ANA@example.com")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["account"] == {
        "email": "ana@example.com",
        "username": "ana",
        "display_name": "Ana",
        "created_at": body["account"]["created_at"],
    }
    assert len(body["csrf_token"]) >= 32
    assert response.headers["cache-control"] == "no-store"
    cookie = set_cookie(response)
    assert cookie["path"] == "/app"
    assert cookie["samesite"].lower() == "strict"
    assert "httponly" in cookie and "secure" in cookie
    assert cookie["max-age"] == str(make_settings().web_session_max_age_hours * 3600)
    assert cookie["value"] not in response.text
    assert "password" not in response.text

    again = client.get("/app/api/session")
    assert again.status_code == 200
    assert again.json()["csrf_token"] == body["csrf_token"]
    assert again.headers["cache-control"] == "no-store"


async def test_the_session_says_the_accounts_key_limit(
    browser: "Browser", make_account: "MakeAccount"
) -> None:
    await make_account(username="ana")
    client = browser(account_max_keys=4)
    signed_in = sign_in(client, "ana@example.com")
    assert signed_in.status_code == 200, signed_in.text
    assert signed_in.json()["limits"] == {"max_keys": 4}
    assert client.get("/app/api/session").json()["limits"] == {"max_keys": 4}


async def test_the_cookie_is_not_secure_only_where_the_setting_says_so(
    browser: "Browser", make_account: "MakeAccount"
) -> None:
    await make_account()
    response = sign_in(browser(web_cookie_secure=False))
    assert "secure" not in set_cookie(response)


async def test_each_sign_in_gets_a_new_token_and_replaces_the_browsers_old_one(
    browser: "Browser", make_account: "MakeAccount"
) -> None:
    await make_account()
    client = browser()
    first = set_cookie(sign_in(client))["value"]
    second = set_cookie(sign_in(client))["value"]
    assert first != second
    # The first session was ended by the second sign-in.
    other = browser()
    other.cookies.set(SESSION_COOKIE, first, domain="testserver", path="/app")
    problem(other.get("/app/api/session"), 401, "not-signed-in")


@pytest.mark.parametrize(
    ("email", "password"),
    [
        ("ana@example.com", "wrong password!"),
        ("nobody@example.com", PASSWORD),
        ("off@example.com", PASSWORD),
    ],
)
async def test_a_failed_sign_in_is_one_401_whatever_the_reason(
    browser: "Browser",
    make_account: "MakeAccount",
    sessions: async_sessionmaker[AsyncSession],
    email: str,
    password: str,
) -> None:
    from lawc.accounts.service import disable_account

    await make_account(email="ana@example.com")
    await make_account(email="off@example.com")
    async with sessions.begin() as session:
        await disable_account(session, email="off@example.com", now=NOW_UTC)
    response = sign_in(browser(), email, password)
    body = problem(response, 401, "sign-in-failed")
    assert body["detail"] == (
        "The email address or password is not right. Check both and try again; after "
        "several failed attempts, signing in is paused for a while."
    )
    assert "set-cookie" not in response.headers
    assert response.headers["cache-control"] == "no-store"


async def test_too_many_failures_get_a_429_with_retry_after(
    browser: "Browser", make_account: "MakeAccount"
) -> None:
    await make_account()
    client = browser(account_login_max_failures=2)
    for _ in range(2):
        problem(sign_in(client, password="wrong password!"), 401, "sign-in-failed")
    response = sign_in(client)
    body = problem(response, 429, "sign-in-throttled")
    assert response.headers["retry-after"] == "900"
    assert "900 seconds" in body["detail"]


async def test_the_sign_in_body_is_checked(browser: "Browser") -> None:
    client = browser()
    for body in ({}, {"email": "a@b.nl"}, {"email": "a@b.nl", "password": "x" * 1025}):
        response = client.post("/app/api/session", json=body, headers={"Origin": ORIGIN})
        problem(response, 422, "invalid-request")


async def test_signing_out_ends_the_session_and_clears_the_cookie(signed_in: "SignIn") -> None:
    client, csrf = await signed_in()
    token = client.cookies.get(SESSION_COOKIE)
    response = client.delete("/app/api/session", headers=unsafe(csrf))
    assert response.status_code == 204
    cleared = set_cookie(response)
    assert cleared["value"] in {"", '""'} and cleared["max-age"] == "0"
    assert cleared["path"] == "/app"
    client.cookies.set(SESSION_COOKIE, str(token), domain="testserver", path="/app")
    problem(client.get("/app/api/session"), 401, "not-signed-in")


async def test_without_a_session_every_account_endpoint_is_a_401(browser: "Browser") -> None:
    client = browser()
    for method, path in (
        ("get", "/app/api/session"),
        ("get", "/app/api/keys"),
        ("get", "/app/api/keys/abcdefabcdef/usage"),
        ("get", "/app/api/watches"),
    ):
        response = getattr(client, method)(path)
        problem(response, 401, "not-signed-in")
        assert response.headers["cache-control"] == "no-store"
    for method, path in (
        ("post", "/app/api/keys"),
        ("delete", "/app/api/keys/abcdefabcdef"),
        ("post", "/app/api/watches"),
        ("delete", "/app/api/watches/1"),
    ):
        response = client.request(method.upper(), path, headers={"Origin": ORIGIN}, json={})
        problem(response, 401, "not-signed-in")


async def test_an_unknown_app_api_path_is_a_404_problem_not_the_web_app(
    browser: "Browser",
) -> None:
    response = browser().get("/app/api/nothing-here")
    problem(response, 404, "not-found")
    assert response.headers["cache-control"] == "no-store"


async def test_a_session_ends_at_its_lifetimes(signed_in: "SignIn", clock: "FrozenClock") -> None:
    client, _ = await signed_in(web_session_idle_hours=1, web_session_max_age_hours=2)
    clock.now += timedelta(minutes=50)
    assert client.get("/app/api/session").status_code == 200
    clock.now += timedelta(minutes=50)
    assert client.get("/app/api/session").status_code == 200
    clock.now += timedelta(minutes=20)  # past the two-hour lifetime
    problem(client.get("/app/api/session"), 401, "not-signed-in")


# --- CSRF and Origin ---------------------------------------------------------------------- #


async def test_an_unsafe_request_without_the_csrf_header_is_refused(signed_in: "SignIn") -> None:
    client, csrf = await signed_in()
    for headers in ({"Origin": ORIGIN}, {"Origin": ORIGIN, "X-CSRF-Token": csrf[:-1] + "x"}, {}):
        response = client.post("/app/api/keys", json={"label": "ci"}, headers=headers)
        body = problem(response, 403, "csrf-check-failed")
        assert "X-CSRF-Token" in body["detail"]
    assert client.get("/app/api/keys").json() == {"data": []}


async def test_a_cross_origin_request_is_refused(signed_in: "SignIn") -> None:
    client, csrf = await signed_in()
    for origin in ("https://evil.example", "http://testserver.evil.example", "null"):
        headers = {"Origin": origin, "X-CSRF-Token": csrf}
        response = client.post("/app/api/keys", json={"label": "ci"}, headers=headers)
        body = problem(response, 403, "csrf-check-failed")
        assert "origin" in body["detail"].lower()
    response = client.post(
        "/app/api/keys",
        json={"label": "ci"},
        headers={"X-CSRF-Token": csrf, "Sec-Fetch-Site": "cross-site"},
    )
    problem(response, 403, "csrf-check-failed")
    assert client.get("/app/api/keys").json() == {"data": []}


async def test_sign_in_from_another_origin_is_refused(
    browser: "Browser", make_account: "MakeAccount"
) -> None:
    await make_account()
    client = browser()
    response = client.post(
        "/app/api/session",
        json={"email": "ana@example.com", "password": PASSWORD},
        headers={"Origin": "https://evil.example"},
    )
    problem(response, 403, "csrf-check-failed")
    assert "set-cookie" not in response.headers


async def test_an_allowed_origin_and_a_request_without_origin_pass(
    browser: "Browser", make_account: "MakeAccount"
) -> None:
    await make_account()
    client = browser(web_allowed_origins="http://localhost:5173")
    response = client.post(
        "/app/api/session",
        json={"email": "ana@example.com", "password": PASSWORD},
        headers={"Origin": "http://localhost:5173"},
    )
    assert response.status_code == 200, response.text
    csrf = response.json()["csrf_token"]
    created = client.post("/app/api/keys", json={"label": "ci"}, headers={"X-CSRF-Token": csrf})
    assert created.status_code == 201, created.text


async def test_the_origin_may_be_https_behind_a_proxy_that_speaks_http(
    browser: "Browser", make_account: "MakeAccount"
) -> None:
    # TLS ends at the tunnel; the API sees http, the browser sends its https origin.
    await make_account()
    client = browser()
    client.base_url = client.base_url.copy_with(scheme="http")
    response = client.post(
        "/app/api/session",
        json={"email": "ana@example.com", "password": PASSWORD},
        headers={"Origin": "https://testserver"},
    )
    assert response.status_code == 200, response.text


# --- keys --------------------------------------------------------------------------------- #


async def test_an_account_creates_lists_and_revokes_its_keys(
    signed_in: "SignIn", sessions: async_sessionmaker[AsyncSession]
) -> None:
    client, csrf = await signed_in()
    response = client.post("/app/api/keys", json={"label": "laptop"}, headers=unsafe(csrf))
    assert response.status_code == 201, response.text
    created = response.json()
    assert created["key"].startswith(f"lawc_{created['prefix']}_")
    assert created["label"] == "laptop"
    async with sessions() as session:
        row = await session.scalar(select(ApiKey).where(ApiKey.prefix == created["prefix"]))
    assert row is not None
    assert row.owner == "ana@example.com" and row.account_id is not None
    assert created["key"] not in json.dumps({"hash": row.key_sha256})

    listed = client.get("/app/api/keys").json()["data"]
    assert listed == [
        {
            "prefix": created["prefix"],
            "label": "laptop",
            "created_at": listed[0]["created_at"],
            "revoked_at": None,
            "last_used": None,
            "daily_quota": 1000,
        }
    ]
    assert "key" not in listed[0]

    # The key works on /v1.
    v1 = client.get("/v1/usage", headers={"Authorization": f"Bearer {created['key']}"})
    assert v1.status_code == 200

    revoked = client.delete(f"/app/api/keys/{created['prefix']}", headers=unsafe(csrf))
    assert revoked.status_code == 204
    [after] = client.get("/app/api/keys").json()["data"]
    assert after["revoked_at"] is not None
    v1 = client.get("/v1/usage", headers={"Authorization": f"Bearer {created['key']}"})
    problem(v1, 401, "revoked-api-key")
    # Revoking again is fine.
    assert (
        client.delete(f"/app/api/keys/{created['prefix']}", headers=unsafe(csrf)).status_code == 204
    )


async def test_an_account_has_a_limited_number_of_active_keys(signed_in: "SignIn") -> None:
    client, csrf = await signed_in(account_max_keys=2)
    prefixes = [
        client.post("/app/api/keys", json={}, headers=unsafe(csrf)).json()["prefix"]
        for _ in range(2)
    ]
    body = problem(
        client.post("/app/api/keys", json={}, headers=unsafe(csrf)), 409, "key-limit-reached"
    )
    assert "2" in body["detail"]
    client.delete(f"/app/api/keys/{prefixes[0]}", headers=unsafe(csrf))
    assert client.post("/app/api/keys", json={}, headers=unsafe(csrf)).status_code == 201


async def test_another_accounts_key_is_a_404_like_a_missing_one(
    signed_in: "SignIn", issue_key: "IssueKey"
) -> None:
    ana, ana_csrf = await signed_in("ana@example.com")
    bo, bo_csrf = await signed_in("bo@example.com")
    bos_key = bo.post("/app/api/keys", json={"label": "bo"}, headers=unsafe(bo_csrf)).json()
    unowned = await issue_key(owner="carl@example.com")
    assert [k["prefix"] for k in ana.get("/app/api/keys").json()["data"]] == []
    for prefix in (bos_key["prefix"], unowned.prefix, "zzzzzzzzzzzz"):
        missing = problem(
            ana.delete(f"/app/api/keys/{prefix}", headers=unsafe(ana_csrf)), 404, "unknown-key"
        )
        usage = problem(ana.get(f"/app/api/keys/{prefix}/usage"), 404, "unknown-key")
        assert missing["detail"].replace(prefix, "P") == usage["detail"].replace(prefix, "P")
    [still] = bo.get("/app/api/keys").json()["data"]
    assert still["revoked_at"] is None
    problem(ana.get("/app/api/keys/NOT-A-PREFIX/usage"), 422, "invalid-request")


async def test_a_keys_usage_by_day(
    signed_in: "SignIn", sessions: async_sessionmaker[AsyncSession], clock: "FrozenClock"
) -> None:
    client, csrf = await signed_in()
    key = client.post("/app/api/keys", json={}, headers=unsafe(csrf)).json()
    for _ in range(3):
        client.get("/v1/sources", headers={"Authorization": f"Bearer {key['key']}"})
    response = client.get(f"/app/api/keys/{key['prefix']}/usage", params={"days": 3})
    assert response.status_code == 200, response.text
    body = response.json()
    today = clock.now.date()
    assert body["prefix"] == key["prefix"]
    assert body["daily_quota"] == 1000
    assert body["days"] == [
        {"day": (today - timedelta(days=2)).isoformat(), "requests": 0, "throttled": 0},
        {"day": (today - timedelta(days=1)).isoformat(), "requests": 0, "throttled": 0},
        {"day": today.isoformat(), "requests": 3, "throttled": 0},
    ]
    assert len(client.get(f"/app/api/keys/{key['prefix']}/usage").json()["days"]) == 30
    [listed] = client.get("/app/api/keys").json()["data"]
    assert listed["last_used"] == today.isoformat()
    for days in (0, 91):
        response = client.get(f"/app/api/keys/{key['prefix']}/usage", params={"days": days})
        problem(response, 422, "invalid-request")


# --- watches ------------------------------------------------------------------------------ #


async def _key(client: TestClient, csrf: str, label: str = "ci") -> dict[str, Any]:
    response = client.post("/app/api/keys", json={"label": label}, headers=unsafe(csrf))
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


async def test_an_account_creates_lists_and_deletes_watches_on_its_keys(
    signed_in: "SignIn",
) -> None:
    client, csrf = await signed_in()
    first, second = await _key(client, csrf, "a"), await _key(client, csrf, "b")
    response = client.post(
        "/app/api/watches",
        json={"key_prefix": first["prefix"], "url": URL, "description": "rent", "type": "wet"},
        headers=unsafe(csrf),
    )
    assert response.status_code == 201, response.text
    watch = response.json()
    assert (watch["key_prefix"], watch["url"], watch["type"]) == (first["prefix"], URL, "wet")
    assert watch["public_key"] and watch["endpoint_id"].startswith("ep_")
    other = client.post(
        "/app/api/watches",
        json={"key_prefix": second["prefix"], "url": URL},
        headers=unsafe(csrf),
    ).json()

    listed = client.get("/app/api/watches").json()["data"]
    assert [(w["id"], w["key_prefix"], w["key_revoked"]) for w in listed] == [
        (watch["id"], first["prefix"], False),
        (other["id"], second["prefix"], False),
    ]
    # deliveries_url is a /v1 path that needs the key, so the web shape leaves it out.
    assert all("deliveries_url" not in w for w in [watch, *listed])
    client.delete(f"/app/api/keys/{second['prefix']}", headers=unsafe(csrf))
    [_, revoked] = client.get("/app/api/watches").json()["data"]
    assert (revoked["id"], revoked["key_revoked"]) == (other["id"], True)
    # The same watch is on /v1 for its key.
    v1 = client.get("/v1/watches", headers={"Authorization": f"Bearer {first['key']}"})
    assert [w["id"] for w in v1.json()["data"]] == [watch["id"]]

    deleted = client.delete(f"/app/api/watches/{watch['id']}", headers=unsafe(csrf))
    assert deleted.status_code == 204
    assert [w["id"] for w in client.get("/app/api/watches").json()["data"]] == [other["id"]]
    problem(
        client.delete(f"/app/api/watches/{watch['id']}", headers=unsafe(csrf)), 404, "unknown-watch"
    )


async def test_a_watch_on_a_class_reads_the_same_in_the_app_and_on_v1(
    signed_in: "SignIn",
) -> None:
    client, csrf = await signed_in()
    key = await _key(client, csrf)
    response = client.post(
        "/app/api/watches",
        json={"key_prefix": key["prefix"], "url": URL, "class": "guidance"},
        headers=unsafe(csrf),
    )
    assert response.status_code == 201, response.text
    watch = response.json()
    assert watch["class"] == "guidance" and "class_" not in watch
    assert client.get("/app/api/watches").json() == {"data": [watch]}
    v1 = client.get("/v1/watches", headers={"Authorization": f"Bearer {key['key']}"})
    [same] = v1.json()["data"]
    assert (same["id"], same["class"]) == (watch["id"], "guidance")


async def test_a_watch_is_checked_as_on_v1(signed_in: "SignIn") -> None:
    client, csrf = await signed_in()
    key = await _key(client, csrf)
    for body, location in (
        ({"url": "http://hooks.example.com/law"}, "body.url"),
        ({"url": URL, "jurisdiction": "ZZ"}, "body.jurisdiction"),
        ({"url": URL, "source": "nope"}, "body.source"),
        ({"url": URL, "class": "law"}, "body.class"),
        ({"url": URL, "work_ids": [999999]}, "body.work_ids"),
        ({"url": URL, "description": "a\x00b"}, "body.description"),
    ):
        response = client.post(
            "/app/api/watches", json={"key_prefix": key["prefix"], **body}, headers=unsafe(csrf)
        )
        found = problem(response, 422, "invalid-request")
        assert found["errors"][0]["location"] == location, body
    response = client.post(
        "/app/api/watches", json={"key_prefix": key["prefix"]}, headers=unsafe(csrf)
    )
    problem(response, 422, "invalid-request")


async def test_a_watch_needs_one_of_the_accounts_active_keys(signed_in: "SignIn") -> None:
    ana, ana_csrf = await signed_in("ana@example.com")
    bo, bo_csrf = await signed_in("bo@example.com")
    bos = await _key(bo, bo_csrf)
    response = ana.post(
        "/app/api/watches", json={"key_prefix": bos["prefix"], "url": URL}, headers=unsafe(ana_csrf)
    )
    problem(response, 404, "unknown-key")
    anas = await _key(ana, ana_csrf)
    ana.delete(f"/app/api/keys/{anas['prefix']}", headers=unsafe(ana_csrf))
    response = ana.post(
        "/app/api/watches",
        json={"key_prefix": anas["prefix"], "url": URL},
        headers=unsafe(ana_csrf),
    )
    body = problem(response, 422, "invalid-request")
    assert body["errors"][0]["location"] == "body.key_prefix"


async def test_another_accounts_watch_is_a_404(signed_in: "SignIn") -> None:
    ana, ana_csrf = await signed_in("ana@example.com")
    bo, bo_csrf = await signed_in("bo@example.com")
    bos = await _key(bo, bo_csrf)
    watch = bo.post(
        "/app/api/watches", json={"key_prefix": bos["prefix"], "url": URL}, headers=unsafe(bo_csrf)
    ).json()
    assert ana.get("/app/api/watches").json() == {"data": []}
    response = ana.delete(f"/app/api/watches/{watch['id']}", headers=unsafe(ana_csrf))
    problem(response, 404, "unknown-watch")
    assert [w["id"] for w in bo.get("/app/api/watches").json()["data"]] == [watch["id"]]


async def test_the_watch_limit_applies(
    signed_in: "SignIn", monkeypatch: pytest.MonkeyPatch
) -> None:
    from lawc.webhooks import watches

    monkeypatch.setattr(watches, "MAX_WATCHES_PER_KEY", 1)
    client, csrf = await signed_in()
    key = await _key(client, csrf)
    body = {"key_prefix": key["prefix"], "url": URL}
    assert client.post("/app/api/watches", json=body, headers=unsafe(csrf)).status_code == 201
    response = client.post("/app/api/watches", json=body, headers=unsafe(csrf))
    problem(response, 409, "watch-limit-reached")


async def test_watches_answer_503_where_the_server_may_not_sign(
    signed_in: "SignIn",
) -> None:
    from lawc.config import LOCAL_WEBHOOK_SIGNING_KEY

    client, csrf = await signed_in(webhook_signing_key=LOCAL_WEBHOOK_SIGNING_KEY)
    problem(client.get("/app/api/watches"), 503, "webhooks-unavailable")
    response = client.post(
        "/app/api/watches", json={"key_prefix": "x", "url": URL}, headers=unsafe(csrf)
    )
    problem(response, 503, "webhooks-unavailable")
    response = client.delete("/app/api/watches/1", headers=unsafe(csrf))
    problem(response, 503, "webhooks-unavailable")


# --- keys without an account, and the public description ------------------------------ #


async def test_a_key_without_an_account_works_on_v1_as_before(
    signed_in: "SignIn",
    sessions: async_sessionmaker[AsyncSession],
    browser: "Browser",
) -> None:
    """Every key issued before W17 has no account: it authenticates, is metered, has its
    watches, and no account sees it."""
    async with sessions.begin() as session:
        issued = await create_key(session, owner="legacy@example.com", daily_quota=2)
    async with sessions() as session:
        row = await session.scalar(select(ApiKey).where(ApiKey.prefix == issued.prefix))
    assert row is not None and row.account_id is None
    client, _ = await signed_in("legacy@example.com")  # an account with the same email
    bearer = {"Authorization": f"Bearer {issued.key}"}
    first = client.get("/v1/sources", headers=bearer)
    assert first.status_code == 200
    assert first.headers["ratelimit-remaining"] == "1"
    watch = client.post("/v1/watches", json={"url": URL}, headers=bearer)
    assert watch.status_code == 201, watch.text
    problem(client.get("/v1/watches", headers=bearer), 429, "quota-exceeded")
    usage = client.get("/v1/usage", headers=bearer).json()
    assert usage["days"][-1]["requests"] == 2
    async with sessions.begin() as session:
        await session.execute(update(ApiKey).values(daily_quota=None))
    assert [w["id"] for w in client.get("/v1/watches", headers=bearer).json()["data"]] == [
        watch.json()["id"]
    ]
    assert client.get("/app/api/keys").json() == {"data": []}
    assert client.get("/app/api/watches").json() == {"data": []}


def test_the_app_api_is_not_in_the_public_description() -> None:
    spec = create_app(Settings(_env_file=None)).openapi()
    assert not [path for path in spec["paths"] if not path.startswith("/v1/")]
    text = json.dumps(spec)
    assert "/app/" not in text and "csrf" not in text.lower()
    for name in ("SignIn", "SessionOut", "AccountOut", "AccountKey", "AppWatch"):
        assert name not in spec["components"]["schemas"], name


async def test_throttling_reads_the_trusted_proxys_client_address_header(
    browser: "Browser", make_account: "MakeAccount", sessions: async_sessionmaker[AsyncSession]
) -> None:
    from lawc.db.models.accounts import LoginAttempt

    await make_account()
    behind_proxy = browser(web_client_ip_header="CF-Connecting-IP")
    direct = browser()
    for client, headers in (
        (behind_proxy, {"CF-Connecting-IP": "198.51.100.7, 10.0.0.1"}),
        (behind_proxy, {}),
        (direct, {"CF-Connecting-IP": "198.51.100.8"}),
    ):
        client.post(
            "/app/api/session",
            json={"email": "ana@example.com", "password": "wrong password!"},
            headers={"Origin": ORIGIN, **headers},
        )
    async with sessions() as session:
        seen = list(await session.scalars(select(LoginAttempt.client_ip).order_by(LoginAttempt.id)))
    # Without the setting the header is ignored: anyone can send it.
    assert seen == ["198.51.100.7", "testclient", "testclient"]


async def test_signing_out_without_a_live_session_still_clears_the_cookie(
    signed_in: "SignIn", clock: "FrozenClock", browser: "Browser"
) -> None:
    client, _ = await signed_in(web_session_idle_hours=1)
    clock.now += timedelta(hours=2)  # the session went idle
    response = client.delete("/app/api/session", headers={"Origin": ORIGIN})
    assert response.status_code == 204
    cleared = set_cookie(response)
    assert cleared["max-age"] == "0" and cleared["path"] == "/app"
    assert response.headers["cache-control"] == "no-store"
    # No cookie at all: the same 204. Another origin: refused.
    assert browser().delete("/app/api/session", headers={"Origin": ORIGIN}).status_code == 204
    other = browser().delete("/app/api/session", headers={"Origin": "https://evil.example"})
    problem(other, 403, "csrf-check-failed")


async def test_signing_out_a_live_session_still_needs_the_csrf_token(signed_in: "SignIn") -> None:
    client, _ = await signed_in()
    problem(client.delete("/app/api/session", headers={"Origin": ORIGIN}), 403, "csrf-check-failed")
    assert client.get("/app/api/session").status_code == 200


async def test_a_body_too_large_is_refused_without_being_cached(browser: "Browser") -> None:
    response = browser().post(
        "/app/api/session",
        content=b"x" * (1024 * 1024 + 1),
        headers={"Origin": ORIGIN, "Content-Type": "application/json"},
    )
    assert response.status_code == 413
    assert response.headers["cache-control"] == "no-store"


def test_a_production_app_needs_the_client_ip_header_and_starts_with_it() -> None:
    # #36: production settings without the header refuse to load (tests/test_config.py),
    # so the API never starts with throttling that sees only the proxy's address.
    real: dict[str, Any] = {
        "env": "production",
        "database_url": "postgresql+psycopg://lawc:real@db:5432/lawc",
        "s3_access_key_id": "GKaaaaaaaaaaaaaaaaaaaaaaaa",
        "s3_secret_access_key": "a-real-secret",
    }
    with pytest.raises(ValidationError, match="LAWC_WEB_CLIENT_IP_HEADER"):
        Settings(_env_file=None, **real)
    app = create_app(Settings(_env_file=None, web_client_ip_header="CF-Connecting-IP", **real))
    assert TestClient(app).get("/healthz").status_code == 200


# --- #38: a failed sweep, and plain http origins ----------------------------------------- #

REAL_PRODUCTION: dict[str, Any] = {
    "env": "production",
    "s3_access_key_id": "GKaaaaaaaaaaaaaaaaaaaaaaaa",
    "s3_secret_access_key": "a-real-secret",
    "web_client_ip_header": "CF-Connecting-IP",
}


async def test_a_failed_sweep_does_not_change_the_sign_in_answer(
    browser: "Browser",
    make_account: "MakeAccount",
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from lawc.accounts import service

    async def broken_prune(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("the database went away")

    monkeypatch.setattr(service, "prune", broken_prune)
    await make_account()
    client = browser()
    for password, status in ((PASSWORD, 200), ("wrong password!", 401)):
        monkeypatch.setattr(service, "_next_sweep", 0.0)  # the sweep is due
        caplog.clear()
        with caplog.at_level("ERROR"):
            response = sign_in(client, password=password)
        assert response.status_code == status, response.text
        [record] = [r for r in caplog.records if r.exc_info is not None]
        assert record.levelname == "ERROR"
        assert record.exc_info is not None and isinstance(record.exc_info[1], RuntimeError)
        assert "sweep" in record.getMessage()
        if status == 200:
            assert set_cookie(response)["value"]


def _over_http(client: TestClient) -> TestClient:
    client.base_url = client.base_url.copy_with(scheme="http")
    return client


@pytest.mark.parametrize("env", ["test", "production"])
async def test_a_plain_http_origin_is_refused_outside_local(
    browser: "Browser", make_account: "MakeAccount", env: str
) -> None:
    await make_account()
    overrides = REAL_PRODUCTION if env == "production" else {}
    client = _over_http(browser(**overrides))
    response = client.post(
        "/app/api/session",
        json={"email": "ana@example.com", "password": PASSWORD},
        headers={"Origin": "http://testserver"},
    )
    problem(response, 403, "csrf-check-failed")
    assert "set-cookie" not in response.headers
    # Its https origin still passes: TLS ends at the proxy, which speaks http to the API.
    response = client.post(
        "/app/api/session",
        json={"email": "ana@example.com", "password": PASSWORD},
        headers={"Origin": "https://testserver"},
    )
    assert response.status_code == 200, response.text


async def test_a_plain_http_origin_passes_on_the_local_stack(
    browser: "Browser", make_account: "MakeAccount"
) -> None:
    # The local stack (and `make web-e2e`) serves the app over http with LAWC_ENV=local.
    await make_account()
    client = _over_http(browser(env="local", web_cookie_secure=False))
    response = client.post(
        "/app/api/session",
        json={"email": "ana@example.com", "password": PASSWORD},
        headers={"Origin": "http://testserver"},
    )
    assert response.status_code == 200, response.text

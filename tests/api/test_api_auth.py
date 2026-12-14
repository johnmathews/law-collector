"""API keys: the format, how they are stored, and every way a request's key is refused.

Acceptance (W13): a request without a key gets a 401 problem body that says how to get
a key; a revoked key gets a 401, different from the missing key's, that does not say
whether some other key exists. The local demo key works locally and nowhere else.
"""

import hashlib
import logging
import re
from collections.abc import Callable
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.api.auth import (
    DEMO_API_KEY,
    DEMO_PREFIX,
    KEY_LENGTH,
    create_key,
    ensure_demo_key,
    generate_key,
    hash_key,
    parse_key,
    revoke_key,
)
from lawc.config import Settings
from lawc.db.models.api import ApiKey

if TYPE_CHECKING:
    from tests.api.conftest import IssueKey, MakeClient

PROBLEM_JSON = "application/problem+json"
KEY_SHAPE = re.compile(r"^lawc_[a-z0-9]{12}_[A-Za-z0-9]{43}$")


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


# --- the key itself ----------------------------------------------------------------- #


def test_a_generated_key_has_the_documented_shape() -> None:
    keys = {generate_key() for _ in range(200)}
    assert len(keys) == 200
    for key in keys:
        assert KEY_SHAPE.match(key), key
        assert len(key) == KEY_LENGTH == 61


def test_parse_key_splits_prefix_and_secret_and_hides_the_secret() -> None:
    key = generate_key()
    parsed = parse_key(key)
    assert parsed is not None
    assert parsed.prefix == key[5:17]
    assert parsed.secret == key[18:]
    assert parsed.secret not in repr(parsed)
    assert parsed.secret not in str(parsed)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "lawc_",
        "lawc_abc_def",
        "sk_live_abcdefabcdef_" + "A" * 43,
        "lawc_ABCDEFGHIJKL_" + "A" * 43,  # the prefix is lower case
        "lawc_abcdefabcdef_" + "A" * 42,  # one character short
        "lawc_abcdefabcdef_" + "A" * 42 + "-",
        " lawc_abcdefabcdef_" + "A" * 43,
    ],
)
def test_parse_key_refuses_anything_else(value: str) -> None:
    assert parse_key(value) is None


def test_the_demo_key_has_the_real_format() -> None:
    parsed = parse_key(DEMO_API_KEY)
    assert parsed is not None
    assert parsed.prefix == DEMO_PREFIX


def test_hash_key_is_the_sha256_of_the_whole_key() -> None:
    key = generate_key()
    assert hash_key(key) == hashlib.sha256(key.encode()).hexdigest()


async def test_only_the_hash_is_stored(sessions: async_sessionmaker[AsyncSession]) -> None:
    async with sessions.begin() as session:
        issued = await create_key(session, owner="ana@example.com", label="ci", daily_quota=50)
    parsed = parse_key(issued.key)
    assert parsed is not None
    async with sessions() as session:
        row = await session.scalar(select(ApiKey).where(ApiKey.prefix == parsed.prefix))
        dumped = (await session.execute(text("SELECT row_to_json(k)::text FROM api_key k"))).all()
    assert row is not None
    assert row.key_sha256 == hash_key(issued.key)
    assert (row.owner, row.label, row.daily_quota, row.revoked_at) == (
        "ana@example.com",
        "ci",
        50,
        None,
    )
    assert parsed.secret not in str(dumped)


async def test_create_key_never_issues_the_demo_prefix(
    sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    import lawc.api.auth as auth

    candidates = iter([f"lawc_{DEMO_PREFIX}_" + "A" * 43, generate_key()])
    monkeypatch.setattr(auth, "generate_key", lambda: next(candidates))
    async with sessions.begin() as session:
        issued = await create_key(session, owner="ana@example.com")
    assert not issued.key.startswith(f"lawc_{DEMO_PREFIX}_")


async def test_create_key_draws_again_when_a_prefix_is_taken(
    sessions: async_sessionmaker[AsyncSession], monkeypatch: pytest.MonkeyPatch
) -> None:
    import lawc.api.auth as auth

    async with sessions.begin() as session:
        first = await create_key(session, owner="ana@example.com")
    clash = f"lawc_{first.prefix}_" + "B" * 43  # the same prefix, another secret
    fresh = generate_key()
    candidates = iter([clash, fresh])
    monkeypatch.setattr(auth, "generate_key", lambda: next(candidates))
    async with sessions.begin() as session:
        second = await create_key(session, owner="bo@example.com")
    assert second.key == fresh


async def test_create_key_refuses_a_blank_owner_and_a_zero_quota(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    async with sessions.begin() as session:
        with pytest.raises(ValueError, match="owner"):
            await create_key(session, owner=" ")
        with pytest.raises(ValueError, match="at least 1"):
            await create_key(session, owner="ana@example.com", daily_quota=0)


async def test_the_demo_key_cannot_be_seeded_outside_a_local_stack(
    sessions: async_sessionmaker[AsyncSession],
    production_settings: Callable[..., Settings],
) -> None:
    async with sessions.begin() as session:
        with pytest.raises(PermissionError, match="LAWC_ENV=production"):
            await ensure_demo_key(session, production_settings())


# --- refusals ----------------------------------------------------------------------- #


def _problem(response: object, status: int, slug: str) -> dict[str, object]:
    from httpx2 import Response

    assert isinstance(response, Response)
    assert response.status_code == status, response.text
    assert response.headers["content-type"] == PROBLEM_JSON
    body = response.json()
    assert isinstance(body, dict)
    assert body["type"] == f"/problems/{slug}"
    assert body["status"] == status
    assert isinstance(body["title"], str) and body["title"]
    assert isinstance(body["detail"], str) and body["detail"]
    return body


def test_a_request_without_a_key_is_told_how_to_send_and_get_one(client: TestClient) -> None:
    response = client.get("/v1/sources")
    body = _problem(response, 401, "missing-api-key")
    detail = str(body["detail"])
    assert "Authorization: Bearer" in detail
    assert "invite-only beta" in detail
    assert "the person who invited you to the beta" in detail  # the default contact
    assert body["instance"] == "/v1/sources"
    assert response.headers["www-authenticate"] == 'Bearer realm="law-collector"'
    assert "ratelimit-limit" not in response.headers


def test_the_contact_comes_from_the_settings(make_client: "MakeClient") -> None:
    client = make_client(api_access_contact="api-access@example.org")
    body = _problem(client.get("/v1/sources"), 401, "missing-api-key")
    assert "api-access@example.org" in str(body["detail"])


def test_a_key_in_x_api_key_is_pointed_at_the_authorization_header(client: TestClient) -> None:
    body = _problem(
        client.get("/v1/sources", headers={"X-API-Key": generate_key()}), 401, "missing-api-key"
    )
    assert "X-API-Key" in str(body["detail"])
    assert "Authorization: Bearer" in str(body["detail"])


def test_a_key_in_the_query_string_is_told_to_be_replaced(client: TestClient) -> None:
    key = generate_key()
    response = client.get("/v1/sources", params={"api_key": key})
    body = _problem(response, 401, "missing-api-key")
    detail = str(body["detail"])
    assert "logs" in detail
    assert "new key" in detail
    assert key not in response.text


@pytest.mark.parametrize(
    "header",
    [
        "Basic YWxhZGRpbjpvcGVuc2VzYW1l",
        "Bearer",
        "Bearer ",
        "Token lawc_abcdefabcdef_" + "A" * 43,
        "lawc_abcdefabcdef_" + "A" * 43,
    ],
)
def test_an_authorization_header_that_is_not_a_bearer_key_is_invalid(
    client: TestClient, header: str
) -> None:
    response = client.get("/v1/sources", headers={"Authorization": header})
    body = _problem(response, 401, "invalid-api-key")
    assert "Bearer" in str(body["detail"])
    assert "A" * 43 not in response.text  # never echo what was sent
    assert response.headers["www-authenticate"] == (
        'Bearer realm="law-collector", error="invalid_token"'
    )


def test_a_bearer_token_that_is_not_shaped_like_a_key_is_invalid(client: TestClient) -> None:
    body = _problem(client.get("/v1/sources", headers=bearer("not-a-key")), 401, "invalid-api-key")
    assert "lawc_" in str(body["detail"])
    assert "61 characters" in str(body["detail"])


async def test_an_unknown_key_and_a_known_prefix_with_a_wrong_secret_look_the_same(
    client: TestClient, issue_key: "IssueKey"
) -> None:
    issued = await issue_key()
    parsed = parse_key(issued.key)
    assert parsed is not None
    wrong_secret = f"lawc_{parsed.prefix}_" + "Z" * 43
    unknown = client.get("/v1/sources", headers=bearer(generate_key()))
    guessed = client.get("/v1/sources", headers=bearer(wrong_secret))
    assert _problem(unknown, 401, "invalid-api-key") == _problem(guessed, 401, "invalid-api-key")
    assert unknown.headers["www-authenticate"] == guessed.headers["www-authenticate"]


async def test_a_valid_key_is_accepted(client: TestClient, issue_key: "IssueKey") -> None:
    issued = await issue_key()
    response = client.get("/v1/sources", headers=bearer(issued.key))
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "application/json"


async def test_a_revoked_key_gets_its_own_401_at_once(
    client: TestClient, issue_key: "IssueKey", sessions: async_sessionmaker[AsyncSession]
) -> None:
    issued = await issue_key()
    assert client.get("/v1/sources", headers=bearer(issued.key)).status_code == 200

    async with sessions.begin() as session:
        result = await revoke_key(session, issued.prefix)
    assert result is not None and result.revoked_at is not None

    response = client.get("/v1/sources", headers=bearer(issued.key))
    revoked = _problem(response, 401, "revoked-api-key")
    missing = _problem(client.get("/v1/sources"), 401, "missing-api-key")
    assert revoked["detail"] != missing["detail"]
    assert revoked["title"] != missing["title"]
    detail = str(revoked["detail"])
    assert "revoked on 2026-" in detail
    assert issued.prefix in detail
    assert "new key" in detail
    assert response.headers["www-authenticate"] == (
        'Bearer realm="law-collector", error="invalid_token"'
    )


async def test_a_revoked_prefix_with_a_wrong_secret_does_not_say_it_was_revoked(
    client: TestClient, issue_key: "IssueKey", sessions: async_sessionmaker[AsyncSession]
) -> None:
    issued = await issue_key()
    async with sessions.begin() as session:
        await revoke_key(session, issued.prefix)
    guessed = client.get("/v1/sources", headers=bearer(f"lawc_{issued.prefix}_" + "Z" * 43))
    _problem(guessed, 401, "invalid-api-key")


async def test_revoking_twice_keeps_the_first_date(
    sessions: async_sessionmaker[AsyncSession], issue_key: "IssueKey"
) -> None:
    issued = await issue_key()
    async with sessions.begin() as session:
        first = await revoke_key(session, issued.prefix)
    async with sessions.begin() as session:
        second = await revoke_key(session, issued.prefix)
    assert first is not None and second is not None
    assert second.revoked_at == first.revoked_at
    async with sessions.begin() as session:
        assert await revoke_key(session, "nosuchprefix") is None


# --- the local demo key --------------------------------------------------------------- #


async def test_the_demo_key_works_on_a_local_stack_and_seeds_its_owner_once(
    client: TestClient, sessions: async_sessionmaker[AsyncSession]
) -> None:
    for _ in range(2):
        response = client.get("/v1/sources", headers=bearer(DEMO_API_KEY))
        assert response.status_code == 200, response.text
    async with sessions() as session:
        rows = (await session.scalars(select(ApiKey))).all()
    assert [(row.prefix, row.owner, row.label) for row in rows] == [
        (DEMO_PREFIX, "demo@example.com", "demo")
    ]
    assert rows[0].key_sha256 == hash_key(DEMO_API_KEY)


async def test_the_demo_key_is_never_accepted_in_production(
    make_client: "MakeClient",
    production_settings: Callable[..., Settings],
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    # A local process seeds the demo row; a production process on the same database
    # (a copied local database, say) must still refuse the key, and seed nothing.
    local = make_client()
    assert local.get("/v1/sources", headers=bearer(DEMO_API_KEY)).status_code == 200

    production = make_client(production_settings())
    _problem(production.get("/v1/sources", headers=bearer(DEMO_API_KEY)), 401, "invalid-api-key")

    async with sessions.begin() as session:
        await session.execute(text("DELETE FROM api_usage"))
        await session.execute(text("DELETE FROM api_key"))
    _problem(production.get("/v1/sources", headers=bearer(DEMO_API_KEY)), 401, "invalid-api-key")
    async with sessions() as session:
        assert (await session.scalars(select(ApiKey))).all() == []


def test_the_demo_key_is_refused_outside_a_local_stack(make_client: "MakeClient") -> None:
    client = make_client(env="test")
    _problem(client.get("/v1/sources", headers=bearer(DEMO_API_KEY)), 401, "invalid-api-key")


# --- secrets stay secret ------------------------------------------------------------- #


async def test_no_log_record_holds_a_secret(
    client: TestClient,
    sessions: async_sessionmaker[AsyncSession],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    async with sessions.begin() as session:
        issued = await create_key(session, owner="ana@example.com")
        revoked = await create_key(session, owner="bo@example.com")
    async with sessions.begin() as session:
        await revoke_key(session, revoked.prefix)
    secrets = [issued.key[18:], revoked.key[18:], DEMO_API_KEY[18:]]

    client.get("/v1/sources", headers=bearer(issued.key))
    client.get("/v1/sources", headers=bearer(revoked.key))
    client.get("/v1/sources", headers=bearer(f"lawc_{issued.prefix}_" + "Q" * 43))
    client.get("/v1/sources", headers=bearer(DEMO_API_KEY))

    assert caplog.records, "the refusals should be logged"
    for record in caplog.records:
        flat = f"{record.getMessage()} {vars(record)}"
        for secret in [*secrets, "Q" * 43]:
            assert secret not in flat, record

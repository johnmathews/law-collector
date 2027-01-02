"""`/v1/watches`: create, list, read and delete watches; each key sees only its own."""

import base64
import re
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from lawc.api.routes.watches import webhooks_ready
from lawc.config import LOCAL_WEBHOOK_SIGNING_KEY
from lawc.webhooks.signing import SigningKey
from lawc.webhooks.watches import MAX_WATCHES_PER_KEY

if TYPE_CHECKING:
    from tests.webhooks.conftest import CreateWatch, Seeder

URL = "https://hooks.example.com/law"
ENDPOINT_ID = re.compile(r"^ep_[a-z2-7]{26}$")
PRODUCTION = {
    "s3_access_key_id": "GKaaaaaaaaaaaaaaaaaaaaaaaa",
    "s3_secret_access_key": "x",
    "web_client_ip_header": "CF-Connecting-IP",
}
WATCH_ENDPOINTS = (
    ("post", "/v1/watches"),
    ("get", "/v1/watches"),
    ("get", "/v1/watches/1"),
    ("delete", "/v1/watches/1"),
    ("get", "/v1/watches/1/deliveries"),
)


def problem(response: Any, status: int, slug: str) -> dict[str, Any]:
    assert response.status_code == status, response.text
    assert response.headers["content-type"] == "application/problem+json"
    body: dict[str, Any] = response.json()
    assert body["type"] == f"/problems/{slug}"
    return body


def changes_position(cursor: str) -> int:
    text = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
    kind, _, position = text.partition(":")
    assert kind == "c1"
    return int(position)


async def test_a_watch_is_created_with_its_endpoint_id_and_public_key(
    client: TestClient, headers: dict[str, str], seed: "Seeder", signing_key: SigningKey
) -> None:
    await seed.toy({"native_id": "A"})
    work_id = await seed.work_id("A")
    response = client.post(
        "/v1/watches",
        json={
            "url": URL,
            "description": "rent law",
            "jurisdiction": "xx",
            "source": "toy_source",
            "class": "legislation",
            "type": "wet",
            "work_ids": [work_id],
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    watch = response.json()
    assert response.headers["location"] == f"/v1/watches/{watch['id']}"
    assert ENDPOINT_ID.match(watch["endpoint_id"])
    assert watch["public_key"] == signing_key.public_key
    assert watch["signature_scheme"] == "v2a"
    assert watch["url"] == URL
    assert watch["description"] == "rent law"
    assert (watch["jurisdiction"], watch["source"], watch["type"]) == ("XX", "toy_source", "wet")
    assert watch["class"] == "legislation" and "class_" not in watch
    assert watch["work_ids"] == [work_id]
    assert watch["status"] == "active"
    assert watch["disabled_at"] is None and watch["disabled_reason"] is None
    assert watch["consecutive_failures"] == 0 and watch["paused_until"] is None
    assert watch["last_delivered_at"] is None
    assert watch["deliveries_url"] == f"/v1/watches/{watch['id']}/deliveries"
    assert changes_position(watch["starts_after"]) >= 0
    assert "secret" not in response.text and "whsk_" not in response.text

    # GET answers the same object.
    again = client.get(f"/v1/watches/{watch['id']}", headers=headers)
    assert again.status_code == 200 and again.json() == watch
    listed = client.get("/v1/watches", headers=headers)
    assert listed.status_code == 200 and listed.json() == {"data": [watch]}


async def test_every_watch_gets_its_own_endpoint_id(create_watch: "CreateWatch") -> None:
    first, second = await create_watch(), await create_watch()
    assert first["endpoint_id"] != second["endpoint_id"]
    assert first["public_key"] == second["public_key"]


async def test_a_watch_without_filters_is_accepted(create_watch: "CreateWatch") -> None:
    watch = await create_watch()
    filters = ("jurisdiction", "source", "class", "type", "work_ids")
    assert [watch[name] for name in filters] == [None] * 5


async def test_one_key_never_sees_another_keys_watches(
    client: TestClient,
    headers: dict[str, str],
    other_headers: Callable[[], Awaitable[dict[str, str]]],
    create_watch: "CreateWatch",
) -> None:
    mine = await create_watch()
    theirs_headers = await other_headers()
    theirs = await create_watch(headers=theirs_headers)

    assert [w["id"] for w in client.get("/v1/watches", headers=headers).json()["data"]] == [
        mine["id"]
    ]
    assert [w["id"] for w in client.get("/v1/watches", headers=theirs_headers).json()["data"]] == [
        theirs["id"]
    ]

    # Another key's watch answers exactly as a watch that does not exist.
    missing = 10**9
    for path in ("/v1/watches/{}", "/v1/watches/{}/deliveries"):
        foreign = problem(
            client.get(path.format(theirs["id"]), headers=headers), 404, "unknown-watch"
        )
        absent = problem(client.get(path.format(missing), headers=headers), 404, "unknown-watch")
        assert foreign["detail"].replace(str(theirs["id"]), "N") == absent["detail"].replace(
            str(missing), "N"
        )
    problem(client.delete(f"/v1/watches/{theirs['id']}", headers=headers), 404, "unknown-watch")
    # Their watch is untouched.
    assert client.get(f"/v1/watches/{theirs['id']}", headers=theirs_headers).status_code == 200


async def test_a_deleted_watch_is_gone(
    client: TestClient, headers: dict[str, str], create_watch: "CreateWatch"
) -> None:
    watch = await create_watch()
    response = client.delete(f"/v1/watches/{watch['id']}", headers=headers)
    assert response.status_code == 204 and response.content == b""
    problem(client.get(f"/v1/watches/{watch['id']}", headers=headers), 404, "unknown-watch")
    problem(client.delete(f"/v1/watches/{watch['id']}", headers=headers), 404, "unknown-watch")
    assert client.get("/v1/watches", headers=headers).json() == {"data": []}


@pytest.mark.parametrize(
    ("body", "location", "says"),
    [
        ({"url": "http://hooks.example.com/law"}, "body.url", "https://"),
        ({"url": "https://127.0.0.1/law"}, "body.url", "127.0.0.1"),
        ({"url": "https://localhost/law"}, "body.url", "localhost"),
        ({"url": "https://u:p@hooks.example.com/law"}, "body.url", "user name or password"),
        ({"url": "https://hooks.example.com/la\x00w"}, "body.url", "NUL"),
        ({"url": f"https://{'a' * 64}.example.com/law"}, "body.url", "63 characters"),
        ({"url": URL, "jurisdiction": "ZZ"}, "body.jurisdiction", "XX"),
        ({"url": URL, "source": "nope"}, "body.source", "toy_source"),
        ({"url": URL, "class": "law"}, "body.class", "regulator_rules"),
        ({"url": URL, "class_": "guidance"}, "body.class_", "not permitted"),
        ({"url": URL, "type": "w\x00t"}, "body.type", "NUL"),
        ({"url": URL, "description": "d\x00"}, "body.description", "NUL"),
        ({"url": URL, "work_ids": [10**9]}, "body.work_ids", str(10**9)),
    ],
)
async def test_an_invalid_watch_is_a_422_that_says_what_to_fix(
    client: TestClient, headers: dict[str, str], body: dict[str, Any], location: str, says: str
) -> None:
    refused = problem(
        client.post("/v1/watches", json=body, headers=headers), 422, "invalid-request"
    )
    assert [error["location"] for error in refused["errors"]] == [location]
    assert says in refused["detail"]
    assert client.get("/v1/watches", headers=headers).json() == {"data": []}


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"url": URL, "work_ids": []},
        {"url": URL, "work_ids": list(range(1, 102))},
        {"url": URL, "description": "x" * 201},
        {"url": URL, "unknown": 1},
        {"url": 7},
    ],
)
async def test_a_malformed_body_is_a_422(
    client: TestClient, headers: dict[str, str], body: dict[str, Any]
) -> None:
    refused = problem(
        client.post("/v1/watches", json=body, headers=headers), 422, "invalid-request"
    )
    assert all(error["location"].startswith("body") for error in refused["errors"])


async def test_a_withdrawn_work_cannot_be_watched(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    await seed.toy({"native_id": "A"})
    work_id = await seed.work_id("A")
    await seed.toy(seed.withdrawal("A"))
    refused = problem(
        client.post("/v1/watches", json={"url": URL, "work_ids": [work_id]}, headers=headers),
        422,
        "invalid-request",
    )
    assert "withdrawn" in refused["detail"]


async def test_http_is_accepted_only_where_local_is_set_explicitly(
    make_app: Callable[..., FastAPI], headers: dict[str, str]
) -> None:
    body = {"url": "http://hooks.example.com/law"}
    local = TestClient(make_app(env="local"))
    assert local.post("/v1/watches", json=body, headers=headers).status_code == 201
    for app in (make_app(), make_app(env="test")):
        refused = problem(
            TestClient(app).post("/v1/watches", json=body, headers=headers), 422, "invalid-request"
        )
        assert "https://" in refused["detail"]


async def test_a_key_may_have_a_limited_number_of_watches(
    client: TestClient, headers: dict[str, str], create_watch: "CreateWatch"
) -> None:
    for _ in range(MAX_WATCHES_PER_KEY):
        last = await create_watch()
    refused = problem(
        client.post("/v1/watches", json={"url": URL}, headers=headers), 409, "watch-limit-reached"
    )
    assert str(MAX_WATCHES_PER_KEY) in refused["detail"]
    # Deleting one makes room again.
    assert client.delete(f"/v1/watches/{last['id']}", headers=headers).status_code == 204
    assert client.post("/v1/watches", json={"url": URL}, headers=headers).status_code == 201


@pytest.mark.parametrize(
    "env",
    [
        {"env": "production", **PRODUCTION},
        {"env": "test"},
        {},  # LAWC_ENV not set: not local
    ],
    ids=["production", "test", "unset"],
)
async def test_the_local_key_refuses_every_watch_endpoint_unless_local_is_explicit(
    make_app: Callable[..., FastAPI], headers: dict[str, str], env: dict[str, Any]
) -> None:
    client = TestClient(make_app(webhook_signing_key=LOCAL_WEBHOOK_SIGNING_KEY, **env))
    for method, path in WATCH_ENDPOINTS:
        kwargs: dict[str, Any] = {"json": {"url": URL}} if method == "post" else {}
        body = problem(
            getattr(client, method)(path, headers=headers, **kwargs), 503, "webhooks-unavailable"
        )
        assert "signing key" in body["detail"]
        assert "whsk_" not in body["detail"]


async def test_the_local_key_serves_watches_where_local_is_explicit(
    make_app: Callable[..., FastAPI], headers: dict[str, str]
) -> None:
    client = TestClient(make_app(env="local", webhook_signing_key=LOCAL_WEBHOOK_SIGNING_KEY))
    response = client.post("/v1/watches", json={"url": URL}, headers=headers)
    assert response.status_code == 201, response.text
    assert (
        response.json()["public_key"]
        == SigningKey.from_secret(LOCAL_WEBHOOK_SIGNING_KEY).public_key
    )


async def test_a_caller_without_a_key_learns_nothing_about_the_signing_key(
    make_app: Callable[..., FastAPI],
) -> None:
    """The key is checked first: without one, a server that cannot sign answers 401, as
    any other, not the 503 that says how it is set up."""
    client = TestClient(
        make_app(env="production", webhook_signing_key=LOCAL_WEBHOOK_SIGNING_KEY, **PRODUCTION)
    )
    for method, path in WATCH_ENDPOINTS:
        kwargs: dict[str, Any] = {"json": {"url": URL}} if method == "post" else {}
        for auth in ({}, {"Authorization": "Bearer lawc_nope"}):
            response = getattr(client, method)(path, headers=auth, **kwargs)
            assert response.status_code == 401, (method, path, response.text)
            assert "signing" not in response.text


async def test_the_signing_key_check_needs_a_key_of_its_own(
    make_app: Callable[..., FastAPI], headers: dict[str, str]
) -> None:
    """`webhooks_ready` authenticates itself rather than relying on running after the
    router's key check: on a route of its own, it still answers 401 first."""
    app = make_app(env="production", webhook_signing_key=LOCAL_WEBHOOK_SIGNING_KEY, **PRODUCTION)
    app.router.add_api_route(
        "/v1/probe", lambda: {"ok": True}, dependencies=[Depends(webhooks_ready)]
    )
    client = TestClient(app)
    response = client.get("/v1/probe")
    assert response.status_code == 401, response.text
    assert "signing" not in response.text
    body = problem(client.get("/v1/probe", headers=headers), 503, "webhooks-unavailable")
    assert "signing key" in body["detail"]


async def test_production_with_a_real_key_serves_its_public_key(
    make_app: Callable[..., FastAPI], headers: dict[str, str]
) -> None:
    key = SigningKey.generate()
    client = TestClient(make_app(env="production", webhook_signing_key=key.secret, **PRODUCTION))
    response = client.post("/v1/watches", json={"url": URL}, headers=headers)
    assert response.status_code == 201, response.text
    assert response.json()["public_key"] == key.public_key
    assert key.secret not in response.text


def test_the_watch_endpoints_are_described_with_their_problems(client: TestClient) -> None:
    spec = client.get("/v1/openapi.json").json()
    paths = spec["paths"]
    assert set(paths["/v1/watches"]) == {"get", "post"}
    assert set(paths["/v1/watches/{id}"]) == {"get", "delete"}
    assert set(paths["/v1/watches/{id}/deliveries"]) == {"get"}
    create = paths["/v1/watches"]["post"]
    assert "201" in create["responses"]
    for status in ("401", "409", "422", "429", "503"):
        assert list(create["responses"][status]["content"]) == ["application/problem+json"]
    for name in ("Watch", "WatchList", "Delivery", "DeliveryPage", "Attempt", "WatchCreate"):
        for field, schema in spec["components"]["schemas"][name]["properties"].items():
            assert schema.get("description"), f"{name}.{field}"

"""Every error the app returns is an RFC 9457 problem with a user-facing `detail`."""

import logging
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response

from lawc.api.errors import PROBLEM_TYPES, ProblemError, problem_type
from lawc.config import Settings

if TYPE_CHECKING:
    from tests.api.conftest import IssueKey, MakeClient

PROBLEM_JSON = "application/problem+json"
MEMBERS = {"type", "title", "status", "detail", "instance"}


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def _problem(response: Response, status: int, type_: str) -> dict[str, object]:
    assert response.status_code == status, response.text
    assert response.headers["content-type"] == PROBLEM_JSON
    body = response.json()
    assert isinstance(body, dict)
    assert body.keys() >= MEMBERS
    assert body["type"] == type_
    assert body["status"] == status
    return body


def test_an_unknown_path_is_a_404_problem(client: TestClient) -> None:
    body = _problem(client.get("/v2/works"), 404, "/problems/not-found")
    assert body["instance"] == "/v2/works"
    assert "/v2/works" in str(body["detail"])
    assert "/docs" in str(body["detail"])


def test_a_wrong_method_is_a_405_problem_with_allow(client: TestClient) -> None:
    response = client.post("/healthz")
    body = _problem(response, 405, "/problems/method-not-allowed")
    assert "POST" in str(body["detail"])
    assert "GET" in response.headers["allow"]


async def test_an_invalid_parameter_is_a_422_problem_listing_each_error(
    client: TestClient, issue_key: "IssueKey"
) -> None:
    issued = await issue_key()
    response = client.get("/v1/usage", params={"days": "lots"}, headers=bearer(issued.key))
    body = _problem(response, 422, "/problems/invalid-request")
    errors = body["errors"]
    assert isinstance(errors, list) and len(errors) == 1
    assert errors[0]["location"] == "query.days"
    assert errors[0]["message"]
    assert "input" not in errors[0]
    assert "query.days" in str(body["detail"])
    assert "/docs" in str(body["detail"])


def test_an_unexpected_error_is_a_500_problem_without_a_traceback(
    make_client: "MakeClient", caplog: pytest.LogCaptureFixture
) -> None:
    client = make_client(raise_server_exceptions=False)

    @client.app.get("/boom")  # type: ignore[attr-defined, untyped-decorator]
    def boom() -> None:
        msg = "the secret internals of the failure"
        raise RuntimeError(msg)

    with caplog.at_level(logging.ERROR):
        response = client.get("/boom")
    body = _problem(response, 500, "/problems/internal-error")
    request_id = body["request_id"]
    assert isinstance(request_id, str) and len(request_id) == 32
    assert request_id in str(body["detail"])
    assert "secret internals" not in response.text
    assert "Traceback" not in response.text
    logged = [r for r in caplog.records if getattr(r, "request_id", None) == request_id]
    assert logged and logged[0].exc_info is not None


def test_an_unreachable_database_is_a_503_problem(make_client: "MakeClient") -> None:
    # Nothing listens on port 1; the key lookup cannot connect.
    settings = Settings(_env_file=None, database_url="postgresql+psycopg://u:p@127.0.0.1:1/x")
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    from lawc.api.app import create_app

    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    client = TestClient(create_app(settings, engine=engine), raise_server_exceptions=False)
    response = client.get("/v1/sources", headers=bearer("lawc_abcdefabcdef_" + "A" * 43))
    body = _problem(response, 503, "/problems/service-unavailable")
    assert response.headers["retry-after"] == "30"
    assert "database" in str(body["detail"])
    assert "127.0.0.1" not in response.text
    assert "request_id" in body


def test_a_problem_error_carries_its_type_detail_headers_and_extensions(
    make_client: "MakeClient",
) -> None:
    client = make_client()
    teapot = problem_type("test-teapot", 418, "Teapot", "The server is a teapot.")

    @client.app.get("/teapot")  # type: ignore[attr-defined, untyped-decorator]
    def raise_teapot() -> None:
        raise ProblemError(teapot, "No coffee here: ask the kitchen.", headers={"X-T": "1"}, pot=2)

    try:
        response = client.get("/teapot")
        body = _problem(response, 418, "/problems/test-teapot")
        assert body["title"] == "Teapot"
        assert body["detail"] == "No coffee here: ask the kitchen."
        assert body["pot"] == 2
        assert response.headers["x-t"] == "1"

        page = client.get("/problems/test-teapot")
        assert page.status_code == 200
        assert page.headers["content-type"].startswith("text/html")
        assert "The server is a teapot." in page.text
    finally:
        del PROBLEM_TYPES["test-teapot"]


def test_a_problem_type_is_defined_once() -> None:
    with pytest.raises(ValueError, match="already"):
        problem_type("not-found", 404, "Again", "A second definition.")


@pytest.mark.parametrize(
    "slug",
    [
        "missing-api-key",
        "invalid-api-key",
        "revoked-api-key",
        "quota-exceeded",
        "not-found",
        "unknown-source",
        "method-not-allowed",
        "invalid-request",
        "internal-error",
        "service-unavailable",
    ],
)
def test_each_problem_type_has_a_page(client: TestClient, slug: str) -> None:
    page = client.get(f"/problems/{slug}")
    assert page.status_code == 200
    kind = PROBLEM_TYPES[slug]
    assert kind.title in page.text
    assert str(kind.status) in page.text
    assert "<script" not in page.text


def test_an_unknown_problem_type_page_is_a_404_problem(client: TestClient) -> None:
    body = _problem(client.get("/problems/nope"), 404, "/problems/not-found")
    assert "no problem type 'nope'" in str(body["detail"])


def test_a_body_over_one_mebibyte_is_a_413_problem(make_client: "MakeClient") -> None:
    client = make_client()

    @client.app.post("/echo")  # type: ignore[attr-defined, untyped-decorator]
    def echo(body: dict[str, str]) -> dict[str, str]:
        return body

    small = client.post("/echo", json={"a": "b"})
    assert small.status_code == 200
    payload = b'{"a": "' + b"x" * (1024 * 1024) + b'"}'
    response = client.post("/echo", content=payload, headers={"Content-Type": "application/json"})
    body = _problem(response, 413, "about:blank")
    assert body["title"] == "Content Too Large"
    assert "1 MiB" in str(body["detail"])

    # Without a Content-Length (a chunked upload), the limit holds while the body is read.
    chunked = client.post(
        "/echo",
        content=iter([payload[: len(payload) // 2], payload[len(payload) // 2 :]]),
        headers={"Content-Type": "application/json"},
    )
    assert "content-length" not in chunked.request.headers
    body = _problem(chunked, 413, "about:blank")
    assert "1 MiB" in str(body["detail"])

"""Tests for lawc.roles: the API process the image runs (`lawc api`).

The app itself is `lawc.api` (W13; tests in tests/api/). These tests pin what the local
stack and the Compose healthcheck rely on: `/healthz` at the root, with no key. The app
port is the public one, so outside the local stack it answers 404 at /metrics, and the
API's metrics are served on a port of their own (W18; docs/operations.md §1). The
worker and the command line are tested in tests/runs/ (W5).
"""

import urllib.request
from typing import Any

import pytest
from fastapi.testclient import TestClient

from lawc import __version__
from lawc.api.app import create_app as api_create_app
from lawc.config import Settings
from lawc.metrics import MetricsServer
from lawc.metrics import start_metrics_server as real_start_metrics_server
from lawc.product import PRODUCT
from lawc.roles import create_app, serve_app


def _client() -> TestClient:
    return TestClient(create_app(Settings(_env_file=None)))


# LAWC_ENV=production refuses the local-only credentials; nothing here connects.
PRODUCTION: dict[str, Any] = {
    "database_url": "postgresql+psycopg://lawc:unused@db.invalid:5432/lawc",
    "s3_access_key_id": "GKaaaaaaaaaaaaaaaaaaaaaaaa",
    "s3_secret_access_key": "unused",
    "web_client_ip_header": "CF-Connecting-IP",
}


def _settings(**overrides: Any) -> Settings:
    if overrides.get("env", "production") == "production":
        overrides = {**PRODUCTION, **overrides}
    return Settings(_env_file=None, **overrides)


def _served(**overrides: Any) -> TestClient:
    return TestClient(serve_app(_settings(**overrides)))


def test_healthz_reports_ok_and_version_without_a_key() -> None:
    response = _client().get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": __version__}


def test_api_exposes_metrics_without_a_key() -> None:
    # The app itself still has the route; the served app (below) decides who sees it.
    response = _client().get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert "lawc_build_info" in response.text


def test_roles_serves_the_real_api() -> None:
    assert create_app is api_create_app
    client = _client()
    assert client.get("/docs").status_code == 200
    assert client.get("/v1/openapi.json").status_code == 200
    assert client.get("/openapi.json").status_code == 404
    assert client.get("/v1/sources").status_code == 401


# --- W18: /metrics is not on the public port --------------------------------------- #


@pytest.mark.parametrize("env", ["production", "test"])
def test_the_app_port_answers_404_at_metrics(env: str) -> None:
    client = _served(env=env)
    for path in ("/metrics", "/metrics/", "/metrics/anything"):
        for method in ("GET", "HEAD", "POST"):
            response = client.request(method, path)
            assert response.status_code == 404, (method, path)
            assert "lawc_build_info" not in response.text


def test_the_404_at_metrics_is_the_apis_own_not_found() -> None:
    client = _served(env="production")
    blocked = client.get("/metrics")
    unknown = client.get("/no-such-endpoint")
    assert blocked.headers["content-type"] == unknown.headers["content-type"]
    assert blocked.json()["type"] == unknown.json()["type"]
    assert blocked.json()["title"] == unknown.json()["title"]
    assert blocked.json()["detail"].startswith("There is no endpoint at /metrics.")


def test_the_served_app_is_the_api_everywhere_else() -> None:
    client = _served(env="production")
    assert client.get("/healthz").json() == {"status": "ok", "version": __version__}
    assert client.get("/docs").status_code == 200
    assert client.get("/v1/openapi.json").status_code == 200
    assert client.get("/v1/sources").status_code == 401
    # Paths that only start with the same letters are not blocked.
    assert client.get("/metricsx").status_code == 404
    assert "/metricsx" in client.get("/metricsx").json()["detail"]


def test_a_deployment_without_lawc_env_answers_404_at_metrics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LAWC_ENV", raising=False)
    settings = Settings(_env_file=None, **PRODUCTION)
    assert settings.env == "production"
    assert TestClient(serve_app(settings)).get("/metrics").status_code == 404


def test_the_local_stack_keeps_metrics_on_the_app_port() -> None:
    # docker-compose.yml publishes the API on 127.0.0.1 only, and README.md's quick check
    # reads localhost:8100/metrics.
    response = _served(env="local").get("/metrics")
    assert response.status_code == 200
    assert "lawc_build_info" in response.text


def _fetch_metrics(port: int) -> str:
    with urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5) as reply:
        body: bytes = reply.read()
    return body.decode()


def test_run_api_serves_metrics_on_their_own_port(monkeypatch: pytest.MonkeyPatch) -> None:
    import lawc.roles

    started: list[MetricsServer] = []
    seen: dict[str, object] = {}

    def start(port: int) -> MetricsServer:
        server = real_start_metrics_server(port)
        started.append(server)
        return server

    def fake_run(app: object, **kwargs: object) -> None:
        # While the API serves, its metrics answer on the metrics port.
        seen["metrics"] = _fetch_metrics(started[0].port)
        seen["app"] = app
        seen.update(kwargs)

    monkeypatch.setattr(lawc.roles, "start_metrics_server", start)
    monkeypatch.setattr("uvicorn.run", fake_run)
    lawc.roles.run_api(Settings(_env_file=None, api_port=8123, api_metrics_port=0))
    assert "lawc_build_info" in str(seen["metrics"])
    assert seen["port"] == 8123
    assert started[0].port != 8123
    # The server stops with the API.
    assert not started[0].thread.is_alive()
    # The app uvicorn serves on the app port answers 404 at /metrics.
    served = TestClient(seen["app"])  # type: ignore[arg-type]
    assert served.get("/metrics").status_code == 404
    assert served.get("/healthz").status_code == 200


def test_run_api_stops_the_metrics_server_when_the_api_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import lawc.roles

    started: list[MetricsServer] = []

    def start(port: int) -> MetricsServer:
        server = real_start_metrics_server(port)
        started.append(server)
        return server

    def failing_run(app: object, **kwargs: object) -> None:
        raise OSError("address already in use")

    monkeypatch.setattr(lawc.roles, "start_metrics_server", start)
    monkeypatch.setattr("uvicorn.run", failing_run)
    with pytest.raises(OSError, match="address already in use"):
        lawc.roles.run_api(Settings(_env_file=None, api_metrics_port=0))
    assert not started[0].thread.is_alive()


def test_run_api_starts_uvicorn_with_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    import lawc.roles

    seen: dict[str, object] = {}

    def fake_run(app: object, **kwargs: object) -> None:
        seen["app"] = app
        seen.update(kwargs)

    monkeypatch.setattr("uvicorn.run", fake_run)
    lawc.roles.run_api(Settings(_env_file=None, api_port=8123, api_metrics_port=0))
    assert seen["port"] == 8123
    assert seen["host"] == "0.0.0.0"
    assert seen["log_config"] is None
    assert getattr(getattr(seen["app"], "app", None), "title", None) == f"{PRODUCT} API"

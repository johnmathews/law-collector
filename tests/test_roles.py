"""Tests for lawc.roles: the API process the image runs (`lawc api`).

The app itself is `lawc.api` (W13; tests in tests/api/). These tests pin what the local
stack and the Compose healthcheck rely on: `/healthz` and `/metrics` at the root, with
no key. The worker and the command line are tested in tests/runs/ (W5).
"""

import pytest
from fastapi.testclient import TestClient

from lawc import __version__
from lawc.api.app import create_app as api_create_app
from lawc.config import Settings
from lawc.roles import create_app


def _client() -> TestClient:
    return TestClient(create_app(Settings(_env_file=None)))


def test_healthz_reports_ok_and_version_without_a_key() -> None:
    response = _client().get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": __version__}


def test_api_exposes_metrics_without_a_key() -> None:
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


def test_run_api_starts_uvicorn_with_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    import lawc.roles

    seen: dict[str, object] = {}

    def fake_run(app: object, **kwargs: object) -> None:
        seen["app"] = app
        seen.update(kwargs)

    monkeypatch.setattr("uvicorn.run", fake_run)
    lawc.roles.run_api(Settings(_env_file=None, api_port=8123))
    assert seen["port"] == 8123
    assert seen["host"] == "0.0.0.0"
    assert seen["log_config"] is None
    assert getattr(seen["app"], "title", None) == "law-collector API"

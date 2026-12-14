"""Tests for lawc.roles: the placeholder API process the image runs (`lawc api`).

W13 replaces the API app; these tests pin what the local stack and the Compose
healthcheck rely on until then. The worker and the command line are tested in
tests/runs/ (W5).
"""

import pytest
from fastapi.testclient import TestClient

from lawc import __version__
from lawc.config import Settings
from lawc.roles import create_app


def test_healthz_reports_ok_and_version() -> None:
    client = TestClient(create_app())
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": __version__}


def test_api_exposes_metrics() -> None:
    client = TestClient(create_app())
    response = client.get("/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert "lawc_build_info" in response.text


def test_api_serves_no_third_party_docs_pages() -> None:
    # W13 adds the Scalar reference with local assets; the placeholder serves none.
    client = TestClient(create_app())
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404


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

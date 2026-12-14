"""Tests for lawc.roles: the placeholder `api` and `worker` processes the image runs.

W13 replaces the API app and W5 the worker loop; these tests pin what the local stack
and the Compose healthchecks rely on until then.
"""

import threading
import time
import urllib.request

import pytest
from fastapi.testclient import TestClient

from lawc import __version__
from lawc.config import Settings
from lawc.roles import WORKER_HEARTBEATS, create_app, main, run_worker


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


def test_worker_beats_serves_metrics_and_stops() -> None:
    settings = Settings(_env_file=None, metrics_port=0, worker_interval_seconds=0.01)
    stop = threading.Event()
    before = WORKER_HEARTBEATS._value.get()
    served: list[str] = []

    def on_started(port: int) -> None:
        url = f"http://127.0.0.1:{port}/metrics"
        with urllib.request.urlopen(url, timeout=5) as response:
            served.append(response.read().decode())

    thread = threading.Thread(
        target=run_worker,
        kwargs={"settings": settings, "stop": stop, "on_started": on_started},
    )
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while WORKER_HEARTBEATS._value.get() < before + 3 and time.monotonic() < deadline:
            time.sleep(0.01)
    finally:
        stop.set()
        thread.join(timeout=5)

    assert not thread.is_alive()
    assert WORKER_HEARTBEATS._value.get() >= before + 3
    assert "lawc_worker_heartbeats_total" in served[0]


def test_main_without_a_role_exits_with_usage(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as excinfo:
        main([])
    assert excinfo.value.code == 2
    assert "api" in capsys.readouterr().err


def test_main_dispatches_to_the_chosen_role(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr("lawc.roles.run_api", lambda settings: calls.append("api"))
    monkeypatch.setattr(
        "lawc.roles.run_worker", lambda settings, stop=None, on_started=None: calls.append("worker")
    )
    assert main(["api"]) == 0
    assert main(["worker"]) == 0
    assert calls == ["api", "worker"]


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

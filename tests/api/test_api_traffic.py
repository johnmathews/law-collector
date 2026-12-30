"""The counter and the clock of every request to the API process."""

from collections.abc import Awaitable, Callable

import httpx2
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from prometheus_client import CollectorRegistry

from lawc.api.traffic import Traffic, TrafficMetrics, surface_of


@pytest.mark.parametrize(
    ("path", "surface"),
    [
        ("/v1/works", "API"),
        ("/v1", "API"),
        ("/v10", "website"),
        ("/app", "web app"),
        ("/app/api/me", "web app"),
        ("/apple", "website"),
        ("/", "website"),
        ("/docs", "website"),
        ("/healthz", "check"),
        ("/readyz", "check"),
        ("/metrics", "check"),
    ],
)
def test_a_path_belongs_to_a_surface(path: str, surface: str) -> None:
    assert surface_of(path) == surface


@pytest.fixture
def registry() -> CollectorRegistry:
    return CollectorRegistry()


@pytest.fixture
def client(registry: CollectorRegistry) -> TestClient:
    app = FastAPI()
    app.add_middleware(Traffic, metrics=TrafficMetrics(registry))

    @app.get("/v1/ok")
    def ok() -> str:
        return "ok"

    @app.get("/v1/refused")
    def refused() -> None:
        raise HTTPException(401)

    @app.get("/v1/broken")
    def broken() -> None:
        raise RuntimeError("broken")

    @app.get("/readyz")
    def readyz() -> str:
        return "ok"

    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize(
    ("path", "surface", "answer"),
    [
        ("/v1/ok", "API", "2xx"),
        ("/v1/refused", "API", "4xx"),
        ("/v1/none", "API", "4xx"),
        ("/v1/broken", "API", "5xx"),
        ("/readyz", "check", "2xx"),
    ],
)
def test_each_request_counts_once_and_is_timed(
    client: TestClient, registry: CollectorRegistry, path: str, surface: str, answer: str
) -> None:
    response: httpx2.Response = client.get(path)
    assert f"{response.status_code // 100}xx" == answer
    counted = {
        (s.labels["surface"], s.labels["answer"]): s.value
        for family in registry.collect()
        for s in family.samples
        if s.name == "lawc_http_requests_total" and s.value
    }
    assert counted == {(surface, answer): 1}
    name = "lawc_http_request_duration_seconds_count"
    assert registry.get_sample_value(name, {"surface": surface}) == 1


def test_every_counter_starts_at_0(registry: CollectorRegistry) -> None:
    """`rate` sees no increase in a series that starts at 1: the first failure after each deploy."""
    TrafficMetrics(registry)
    surfaces = {surface_of(path) for path in ("/v1", "/app", "/", "/metrics")}
    for surface in surfaces:
        for answer in ("2xx", "3xx", "4xx", "5xx"):
            labels = {"surface": surface, "answer": answer}
            assert registry.get_sample_value("lawc_http_requests_total", labels) == 0
        name = "lawc_http_request_duration_seconds_count"
        assert registry.get_sample_value(name, {"surface": surface}) == 0


async def test_a_client_that_leaves_is_not_an_answer(registry: CollectorRegistry) -> None:
    """Nothing was answered, so there is no answer to count."""

    async def app(scope: object, receive: object, send: object) -> None:
        return None

    async def never(*_: object) -> None:
        raise AssertionError

    traffic = Traffic(app, metrics=TrafficMetrics(registry))
    receive: Callable[[], Awaitable[None]] = never
    await traffic({"type": "http", "path": "/v1/ok"}, receive, never)  # type: ignore[arg-type]
    names = {s.name for f in registry.collect() for s in f.samples if s.value}
    assert "lawc_http_requests_total" not in names


def test_the_app_counts_its_requests(make_client: Callable[..., TestClient]) -> None:
    from prometheus_client import REGISTRY

    labels = {"surface": "check", "answer": "2xx"}
    before = REGISTRY.get_sample_value("lawc_http_requests_total", labels) or 0
    make_client().get("/healthz")
    assert REGISTRY.get_sample_value("lawc_http_requests_total", labels) == before + 1

"""Tests for lawc.metrics: Prometheus exposition for every role."""

import urllib.request

from prometheus_client import CollectorRegistry, Counter

from lawc import __version__
from lawc.metrics import BUILD_INFO, render_metrics, start_metrics_server


def test_build_info_carries_the_package_version() -> None:
    body, _ = render_metrics()
    assert f'lawc_build_info{{version="{__version__}"}} 1.0' in body.decode()
    assert BUILD_INFO is not None


def test_render_metrics_returns_prometheus_text() -> None:
    registry = CollectorRegistry()
    Counter("lawc_test_things", "Things counted in a test.", registry=registry).inc(2)
    body, content_type = render_metrics(registry)
    assert content_type.startswith("text/plain")
    assert "lawc_test_things_total 2.0" in body.decode()


def test_metrics_server_serves_registry_over_http() -> None:
    registry = CollectorRegistry()
    Counter("lawc_test_served", "Served in a test.", registry=registry).inc()
    server = start_metrics_server(port=0, addr="127.0.0.1", registry=registry)
    try:
        url = f"http://127.0.0.1:{server.port}/metrics"
        with urllib.request.urlopen(url, timeout=5) as response:
            assert response.status == 200
            assert "lawc_test_served_total 1.0" in response.read().decode()
    finally:
        server.stop()

"""Prometheus metrics: a shared build-info gauge and helpers to expose a registry.

The API serves `/metrics` on its own port (`render_metrics`). Processes without an HTTP
server, such as the worker, start a small one with `start_metrics_server`.
"""

import threading
from dataclasses import dataclass
from wsgiref.simple_server import WSGIServer

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    REGISTRY,
    CollectorRegistry,
    Gauge,
    generate_latest,
    start_http_server,
)

from lawc import __version__

BUILD_INFO = Gauge("lawc_build_info", "The running lawc version; always 1.", ["version"])
BUILD_INFO.labels(version=__version__).set(1)


def render_metrics(registry: CollectorRegistry = REGISTRY) -> tuple[bytes, str]:
    """Return the registry in Prometheus text format, with its content type."""
    return generate_latest(registry), CONTENT_TYPE_LATEST


@dataclass(frozen=True)
class MetricsServer:
    """A running metrics HTTP server. `port` is the bound port, useful when asked for 0."""

    server: WSGIServer
    thread: threading.Thread

    @property
    def port(self) -> int:
        return int(self.server.server_port)

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


def start_metrics_server(
    port: int,
    addr: str = "0.0.0.0",  # noqa: S104  (scraped from outside the container)
    registry: CollectorRegistry = REGISTRY,
) -> MetricsServer:
    """Serve `registry` at `http://addr:port/metrics` from a background thread."""
    server, thread = start_http_server(port, addr=addr, registry=registry)
    return MetricsServer(server=server, thread=thread)

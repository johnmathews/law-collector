"""Prometheus metrics for the fetch layer, per host and status class.

- `lawc_fetch_requests_total{host,status_class}`: every HTTP exchange, retries included.
  `status_class` is `1xx`..`5xx`, or `network` when no response arrived.
- `lawc_fetch_request_duration_seconds{host,status_class}`: latency of those exchanges.
- `lawc_fetch_results_total{host,outcome}`: one per fetch, by FetchOutcome (W10 reads
  `blocked` and the status mix from these).

Hosts come from the configured policies only, so label cardinality stays small.
"""

from prometheus_client import REGISTRY, CollectorRegistry, Counter, Histogram

_BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0)


def status_class(status: int | None) -> str:
    return "network" if status is None else f"{status // 100}xx"


class FetchMetrics:
    """The fetch metrics, registered on `registry` (the process registry by default)."""

    def __init__(self, registry: CollectorRegistry = REGISTRY) -> None:
        self.requests = Counter(
            "lawc_fetch_requests",
            "HTTP exchanges by the fetch layer, retries included.",
            ["host", "status_class"],
            registry=registry,
        )
        self.duration = Histogram(
            "lawc_fetch_request_duration_seconds",
            "Latency of fetch-layer HTTP exchanges.",
            ["host", "status_class"],
            buckets=_BUCKETS,
            registry=registry,
        )
        self.results = Counter(
            "lawc_fetch_results",
            "Fetches by final outcome.",
            ["host", "outcome"],
            registry=registry,
        )

    def exchange(self, host: str, status: int | None, seconds: float) -> None:
        cls = status_class(status)
        self.requests.labels(host=host, status_class=cls).inc()
        self.duration.labels(host=host, status_class=cls).observe(seconds)

    def result(self, host: str, outcome: str) -> None:
        self.results.labels(host=host, outcome=outcome).inc()


_default: FetchMetrics | None = None


def default_metrics() -> FetchMetrics:
    """The process-wide instance on the default registry, created on first use."""
    global _default
    if _default is None:
        _default = FetchMetrics()
    return _default

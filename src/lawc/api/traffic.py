"""How many requests the API process answers, and how fast (docs/health.md §7.4).

`lawc_api_requests_total` counts the requests of accepted keys, for the quotas. This counts every
request: the API's, the web app's and the website's, refused and failed ones too. The health
checks are a surface of their own, because an uptime check every 30 seconds would hide the rest.

No label holds a path, a key or an account.
"""

from time import perf_counter

from prometheus_client import REGISTRY, CollectorRegistry, Counter, Histogram
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0)
_CHECKS = {"/healthz", "/readyz", "/metrics"}
_SURFACES = (("/v1", "API"), ("/app", "web app"))
_ALL_SURFACES = (*(surface for _, surface in _SURFACES), "website", "check")
_ANSWERS = ("2xx", "3xx", "4xx", "5xx")


def surface_of(path: str) -> str:
    """What part of the site a path belongs to."""
    if path in _CHECKS:
        return "check"
    for prefix, surface in _SURFACES:
        if path == prefix or path.startswith(f"{prefix}/"):
            return surface
    return "website"


class TrafficMetrics:
    """The metrics, registered on `registry` (the process registry by default)."""

    def __init__(self, registry: CollectorRegistry = REGISTRY) -> None:
        self.requests = Counter(
            "lawc_http_requests",
            "Requests answered, by surface and class of answer (2xx to 5xx).",
            ["surface", "answer"],
            registry=registry,
        )
        self.duration = Histogram(
            "lawc_http_request_duration_seconds",
            "The time from a request to the end of its answer.",
            ["surface"],
            buckets=_BUCKETS,
            registry=registry,
        )
        # Each starts at 0: `rate` does not see the first request of a series that starts at 1.
        for surface in _ALL_SURFACES:
            self.duration.labels(surface)
            for answer in _ANSWERS:
                self.requests.labels(surface, answer)


TRAFFIC = TrafficMetrics()


class Traffic:
    """ASGI middleware that counts and times each request. It goes outside every other one."""

    def __init__(self, app: ASGIApp, metrics: TrafficMetrics = TRAFFIC) -> None:
        self.app = app
        self.metrics = metrics

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        surface = surface_of(scope["path"])
        status: int | None = None

        async def seen(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        start = perf_counter()
        try:
            await self.app(scope, receive, seen)
        except Exception:
            # Starlette answers it with a 500, outside of every middleware.
            status = status or 500
            raise
        finally:
            if status is not None:
                self.metrics.requests.labels(surface, f"{status // 100}xx").inc()
                self.metrics.duration.labels(surface).observe(perf_counter() - start)

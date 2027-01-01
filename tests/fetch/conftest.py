"""Portals whose answers a test scripts, for the tests of POST, of keys and of our name."""

from collections.abc import Callable, Mapping
from typing import Any

import httpx2
import pytest
from prometheus_client import CollectorRegistry

from lawc.blobstore import InMemoryBlobStore
from lawc.config import Settings
from lawc.fetch import Fetcher, FetchMetrics, HostPolicy, ManualClock

Answer = httpx2.Response | Exception | Callable[[httpx2.Request], httpx2.Response]


class Portals:
    """Answers each request with the next of `answers`, and the last one from then on."""

    def __init__(self) -> None:
        self.calls: list[httpx2.Request] = []
        self.answers: list[Answer] = [httpx2.Response(200, content=b"{}")]
        self.clock = ManualClock()
        self.store = InMemoryBlobStore()
        self.registry = CollectorRegistry()
        self.metrics = FetchMetrics(self.registry)

    async def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.calls.append(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, httpx2.Response) else answer(request)

    def fetcher(
        self, policies: Mapping[str, HostPolicy], settings: Settings | None = None
    ) -> Fetcher:
        return Fetcher(
            policies,
            self.store,
            transport=httpx2.MockTransport(self.handle),
            clock=self.clock,
            rng=lambda: 1.0,
            metrics=self.metrics,
            settings=settings,
        )

    def sent(self, header: str) -> list[str | None]:
        """The value of one header in each request."""
        return [request.headers.get(header) for request in self.calls]


@pytest.fixture
def portals() -> Portals:
    return Portals()


@pytest.fixture
def policy() -> Callable[..., HostPolicy]:
    """A host that is asked for JSON, and never makes a test wait."""

    def make(**fields: Any) -> HostPolicy:
        quick = {"rate_per_second": 1000.0, "burst": 1000, "max_concurrency": 10}
        return HostPolicy.model_validate({"accept": "application/json", **quick, **fields})

    return make

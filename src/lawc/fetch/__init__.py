"""The fetch layer: every HTTP request law-collector makes goes through `Fetcher` (ADR-0005).

Official machine interfaces only: the layer contacts only hosts with a `HostPolicy`,
identifies itself honestly, paces itself per host, and reports a bot challenge as
`blocked` instead of working around it. See docs/fetch-layer.md.
"""

from lawc.fetch.clock import Clock, ManualClock, SystemClock
from lawc.fetch.errors import FetchError, HashMismatchError, HostNotAllowedError
from lawc.fetch.fetcher import PROJECT_URL, USER_AGENT, Fetcher
from lawc.fetch.metrics import FetchMetrics
from lawc.fetch.policy import HostPolicy, RetryPolicy, Timeouts
from lawc.fetch.result import ExpectedDigests, FetchOutcome, FetchResult, PriorSnapshot

__all__ = [
    "PROJECT_URL",
    "USER_AGENT",
    "Clock",
    "ExpectedDigests",
    "FetchError",
    "FetchMetrics",
    "FetchOutcome",
    "FetchResult",
    "Fetcher",
    "HashMismatchError",
    "HostNotAllowedError",
    "HostPolicy",
    "ManualClock",
    "PriorSnapshot",
    "RetryPolicy",
    "SystemClock",
    "Timeouts",
]

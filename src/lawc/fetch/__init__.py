"""The fetch layer: every HTTP request law-collector makes goes through `Fetcher` (ADR-0005).

The layer contacts only hosts with a `HostPolicy`, identifies itself honestly, paces itself
per host, and reports a bot challenge as `blocked` instead of working around it. Official
machine interfaces come first; when a portal's web pages may be read is in ADR-0022. See
docs/fetch-layer.md.
"""

from lawc.fetch.clock import Clock, ManualClock, SystemClock
from lawc.fetch.errors import FetchError, HashMismatchError, HostNotAllowedError
from lawc.fetch.fetcher import Fetcher
from lawc.fetch.identity import PROJECT_URL, user_agent
from lawc.fetch.metrics import FetchMetrics
from lawc.fetch.policy import HostPolicy, RetryPolicy, Timeouts
from lawc.fetch.request import request_key
from lawc.fetch.result import ExpectedDigests, FetchOutcome, FetchResult, PriorSnapshot

__all__ = [
    "PROJECT_URL",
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
    "request_key",
    "user_agent",
]

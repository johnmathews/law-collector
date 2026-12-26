"""Per-host politeness settings. W5's `source.toml` maps each API host onto a HostPolicy."""

from typing import Self

import httpx2
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_FROZEN = ConfigDict(frozen=True, extra="forbid")


class Timeouts(BaseModel):
    """Seconds to wait for each phase of a request."""

    model_config = _FROZEN

    connect: float = Field(default=10.0, gt=0)
    read: float = Field(default=60.0, gt=0)
    write: float = Field(default=30.0, gt=0)
    pool: float = Field(default=30.0, gt=0)

    def as_httpx(self) -> httpx2.Timeout:
        return httpx2.Timeout(
            connect=self.connect, read=self.read, write=self.write, pool=self.pool
        )


class RetryPolicy(BaseModel):
    """Retries with full-jitter exponential backoff: wait rng() * min(max, base * 2**(n-1)).

    Network errors and `retry_statuses` are retried; a `Retry-After` header replaces the
    computed wait. A blocked response (WAF or challenge) is never retried.

    A `Retry-After` longer than `max_delay_seconds` ends the retries, unless the host has
    long waits and the Fetcher was built with `long_waits` (a run's is). Then:

    - one of up to `max_long_wait_seconds` is waited out, as one of the `max_attempts`;
    - the Fetcher, so a run, spends at most `long_wait_budget_seconds` in such waits on
      the host. A wait that does not fit in what is left is not started. A failed
      document does not end a run, so without this a host that keeps answering 503 would
      hold it for hours per document.

    Both are 0 by default: no long waits.
    """

    model_config = _FROZEN

    max_attempts: int = Field(default=3, ge=1, le=10)
    base_delay_seconds: float = Field(default=1.0, gt=0)
    max_delay_seconds: float = Field(default=60.0, gt=0)
    max_long_wait_seconds: float = Field(default=0.0, ge=0)
    long_wait_budget_seconds: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    retry_statuses: frozenset[int] = frozenset({429, 500, 502, 503, 504})

    @model_validator(mode="after")
    def _base_within_max(self) -> Self:
        if self.base_delay_seconds > self.max_delay_seconds:
            msg = "base_delay_seconds must not exceed max_delay_seconds"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _long_waits_within_a_budget(self) -> Self:
        longest, budget = self.max_long_wait_seconds, self.long_wait_budget_seconds
        if longest == budget == 0:
            return self
        if longest <= self.max_delay_seconds:
            msg = "max_long_wait_seconds must be longer than max_delay_seconds"
            raise ValueError(msg)
        if budget < longest:
            msg = "long_wait_budget_seconds must hold at least one wait of max_long_wait_seconds"
            raise ValueError(msg)
        return self


class HostPolicy(BaseModel):
    """How law-collector treats one API host: pace, headers, retries and what counts as success.

    - `accept` is required: BWB SRU answers 406 without an explicit Accept header (F13).
    - `rate_per_second` and `burst` set a token bucket; `crawl_delay_seconds` is a minimum
      gap between request starts; `max_concurrency` caps requests in flight.
    - `accept_statuses` lists statuses other than 200 that this host's API answers with
      real content. Empty by default: any other status is never success.
    - The User-Agent is the fetch layer's own and cannot be set here.
    """

    model_config = _FROZEN

    accept: str = Field(min_length=1)
    rate_per_second: float = Field(default=1.0, gt=0)
    burst: int = Field(default=1, ge=1)
    crawl_delay_seconds: float = Field(default=0.0, ge=0)
    max_concurrency: int = Field(default=2, ge=1)
    default_headers: dict[str, str] = Field(default_factory=dict)
    accept_statuses: frozenset[int] = frozenset()
    max_body_bytes: int = Field(default=512 * 1024 * 1024, ge=1)
    timeouts: Timeouts = Timeouts()
    retry: RetryPolicy = RetryPolicy()

    @field_validator("default_headers")
    @classmethod
    def _no_identity_or_accept(cls, headers: dict[str, str]) -> dict[str, str]:
        names = {name.lower() for name in headers}
        if "user-agent" in names:
            msg = "User-Agent is set by the fetch layer and cannot be overridden"
            raise ValueError(msg)
        if "accept" in names:
            msg = "set the Accept header with the `accept` field, not default_headers"
            raise ValueError(msg)
        return headers

    @field_validator("accept_statuses")
    @classmethod
    def _non_success_statuses_only(cls, statuses: frozenset[int]) -> frozenset[int]:
        bad = sorted(s for s in statuses if not 100 <= s <= 599 or s in {200, 304})
        if bad:
            msg = f"accept_statuses lists statuses other than 200 and 304 (100-599): got {bad}"
            raise ValueError(msg)
        return statuses

    def headers(self) -> dict[str, str]:
        """The headers every request to this host carries, besides the User-Agent."""
        return {"Accept": self.accept, **self.default_headers}

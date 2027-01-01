"""Per-host politeness settings. W5's `source.toml` maps each API host onto a HostPolicy."""

import math
import re
from typing import Self
from urllib.parse import unquote

import httpx2
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from lawc.config import PORTAL_KEYS

# An error does not repeat what the file says: somebody may have put a key in it.
_FROZEN = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)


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

    A `Retry-After` is a pause for the whole host. How long the caller waits for one is not
    the host's setting but the caller's: `lawc.fetch.pace.Patience`.
    """

    model_config = _FROZEN

    max_attempts: int = Field(default=3, ge=1, le=10)
    base_delay_seconds: float = Field(default=1.0, gt=0)
    max_delay_seconds: float = Field(default=60.0, gt=0)
    retry_statuses: frozenset[int] = frozenset({429, 500, 502, 503, 504})

    @model_validator(mode="after")
    def _base_within_max(self) -> Self:
        if self.base_delay_seconds > self.max_delay_seconds:
            msg = "base_delay_seconds must not exceed max_delay_seconds"
            raise ValueError(msg)
        return self


def has_a_step(path: str) -> bool:
    """Whether a path has a part `.` or `..`, also when it is encoded, more than once, or stands
    between backslashes. A server can take such a part for a step to another page."""
    while (decoded := unquote(path)) != path:
        path = decoded
    return not {".", ".."}.isdisjoint(re.split(r"[/\\]", path))


class HostPolicy(BaseModel):
    """How law-collector treats one API host: pace, headers, retries and what counts as success.

    - `accept` is required: BWB SRU answers 406 without an explicit Accept header (F13).
    - `rate_per_second` and `crawl_delay_seconds` (a minimum gap between request starts) set
      the start rate: the slower of the two counts. The owner can set another rate while
      runs collect (`lawc rates`, docs/fetch-layer.md §3), up to `ceiling_per_minute`.
      Without a ceiling the start rate is the most.
    - `burst` counts only for a command that runs without a database.
    - `max_concurrency` caps the requests in flight of one process.
    - `accept_statuses` lists statuses other than 200 that this host's API answers with
      real content. Empty by default: any other status is never success.
    - `bearer_setting` names the setting that holds the host's key, never the key
      (`lawc.fetch.keys`). Without it the host gets no `Authorization` header.
    - `only_paths` names the only paths that may be asked, for a host whose `robots.txt` forbids
      others. One that ends in `/` stands for all below it. Redirects included.
    - The User-Agent is the fetch layer's own and cannot be set here.
    """

    model_config = _FROZEN

    accept: str = Field(min_length=1)
    rate_per_second: float = Field(default=1.0, gt=0)
    burst: int = Field(default=1, ge=1)
    crawl_delay_seconds: float = Field(default=0.0, ge=0)
    ceiling_per_minute: int | None = Field(default=None, ge=1)
    max_concurrency: int = Field(default=2, ge=1)
    default_headers: dict[str, str] = Field(default_factory=dict)
    bearer_setting: str | None = None
    accept_statuses: frozenset[int] = frozenset()
    only_paths: tuple[str, ...] = ()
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
        if "authorization" in names:
            msg = "name the setting that holds the key with `bearer_setting`, not default_headers"
            raise ValueError(msg)
        return headers

    @field_validator("bearer_setting")
    @classmethod
    def _a_portals_key(cls, name: str | None) -> str | None:
        if name is not None and name not in PORTAL_KEYS:
            known = ", ".join(sorted(PORTAL_KEYS))
            msg = (
                f"bearer_setting names the setting that holds the key, one of: {known}. Never put "
                "the key itself here"
            )
            raise ValueError(msg)
        return name

    @field_validator("accept_statuses")
    @classmethod
    def _non_success_statuses_only(cls, statuses: frozenset[int]) -> frozenset[int]:
        bad = sorted(s for s in statuses if not 100 <= s <= 599 or s in {200, 304})
        if bad:
            msg = f"accept_statuses lists statuses other than 200 and 304 (100-599): got {bad}"
            raise ValueError(msg)
        return statuses

    def may_ask(self, url: httpx2.URL) -> bool:
        """Whether `only_paths` lets this address be asked."""
        path = url.raw_path.decode("ascii").partition("?")[0]
        return not self.only_paths or (
            not has_a_step(path)
            and any(
                path == only or (only.endswith("/") and path.startswith(only))
                for only in self.only_paths
            )
        )

    @model_validator(mode="after")
    def _rates_in_order(self) -> Self:
        if self.start_per_minute < 1:
            msg = "rate_per_second and crawl_delay_seconds must allow at least 1 request a minute"
            raise ValueError(msg)
        if self.ceiling < self.start_per_minute:
            msg = (
                f"ceiling_per_minute is {self.ceiling}, below the start rate of "
                f"{self.start_per_minute} a minute"
            )
            raise ValueError(msg)
        return self

    @property
    def start_per_minute(self) -> int:
        """The rate until the owner sets one, in whole requests per minute, rounded down."""
        rate = 60 * self.rate_per_second
        if self.crawl_delay_seconds > 0:
            rate = min(rate, 60 / self.crawl_delay_seconds)
        return math.floor(rate + 1e-6)  # 60 * (1 / 3) is 19.999...

    @property
    def ceiling(self) -> int:
        """The highest rate anyone can set, in requests per minute."""
        return self.start_per_minute if self.ceiling_per_minute is None else self.ceiling_per_minute

    def headers(self) -> dict[str, str]:
        """The headers every request to this host carries, besides the User-Agent."""
        return {"Accept": self.accept, **self.default_headers}

"""When a request may go out: the pace of each host.

The Fetcher asks a `Pace` before every request (`slot`) and tells it every answer
(`answered`). The pace knows the rate, the pauses a host asked for, and whether the host is
closed. There are two:

- `SharedPace` (`lawc.fetch.shared`): the state is in Postgres, so every process that asks
  the host keeps one pace, and a change counts at once. Runs, commands and the repair agent
  use it.
- `MemoryPace`, here: the state is this process's own, from `source.toml` alone. For tests
  with their own clock, for a re-parse (which sends no request), and for `lawc discover` and
  `lawc count` where no database can be reached.

Both raise a `FetchStoppedError` instead of sending a request that may not go out.
"""

import asyncio
import logging
import math
from collections import defaultdict
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import Protocol

from lawc.fetch.clock import Clock
from lawc.fetch.errors import HostClosedError, PauseTooLongError
from lawc.fetch.policy import HostPolicy
from lawc.fetch.ratelimit import HostLimiter
from lawc.fetch.result import FetchOutcome

logger = logging.getLogger("lawc.fetch")

SHORT_WAIT_SECONDS = 60.0
"""A pause up to this long is an ordinary wait: everybody waits it out, and it is not
counted in a caller's total."""


@dataclass(frozen=True, slots=True)
class Patience:
    """How long a caller waits when a host asks for a pause.

    `longest` is the longest single pause and `total` the most of all pauses longer than
    `SHORT_WAIT_SECONDS` together, per host, in seconds."""

    longest: float
    total: float

    def __post_init__(self) -> None:
        if not (math.isfinite(self.longest) and math.isfinite(self.total)):
            msg = "a patience needs limits"
            raise ValueError(msg)
        if self.longest < 0 or (self.longest > SHORT_WAIT_SECONDS and self.total < self.longest):
            msg = f"a patience must hold its own longest wait, got {self}"
            raise ValueError(msg)


RUN_PATIENCE = Patience(longest=3600, total=10800)
"""A run waits: on 26 December 2026 the EU portal answered "come back in 30 minutes", which
ended a backfill after 3.5 hours (W49)."""
SHORT_PATIENCE = Patience(longest=60, total=0)
"""Interactive commands and the repair agent do not sit silent for an hour."""


@dataclass(frozen=True, slots=True)
class Turn:
    """Permission to send one request. `rate` is the rate it was given at, per minute."""

    rate: int


@dataclass(frozen=True, slots=True)
class Answer:
    """What one request brought: what the pace has to know of it.

    `status` is None when no answer came (a network error or a timeout). `bot_check` tells a
    bot check from any other refusal; both have the outcome `blocked`. `first_byte` is the time to
    the answer's headers, and `retry_after` the pause the host asked for, in seconds."""

    url: str
    status: int | None
    outcome: FetchOutcome
    reason: str
    bot_check: bool = False
    first_byte: float | None = None
    retry_after: float | None = None

    @property
    def refused(self) -> bool:
        return self.outcome is FetchOutcome.BLOCKED

    @property
    def strain(self) -> bool:
        """A server error or no answer: a sign that the host may be asked too much, unless it
        says when to come back (`retry_after`)."""
        return not self.refused and (self.status is None or self.status >= 500)

    @property
    def asks_to_wait(self) -> bool:
        """A 429, or a pause to keep: every process has to hear of it."""
        return not self.refused and (self.status == 429 or (self.retry_after or 0) > 0)


class Pace(Protocol):
    """The pace of every host one caller asks."""

    def slot(self, host: str, policy: HostPolicy) -> AbstractAsyncContextManager[Turn]:
        """Wait for the host's turn; hold one of its places in flight until the exit.

        Raises FetchStoppedError when no request may go out."""
        ...

    async def answered(self, host: str, policy: HostPolicy, turn: Turn, answer: Answer) -> None:
        """Take note of an answer. A refusal closes the host, a `retry_after` pauses it."""
        ...

    def refuses_wait(self, host: str, seconds: float) -> str | None:
        """Why this caller does not wait `seconds` for the host, or None."""
        ...


class Waits:
    """What one caller has left of its patience, per host."""

    def __init__(self, patience: Patience) -> None:
        self._patience = patience
        self._left: defaultdict[str, float] = defaultdict(lambda: patience.total)

    def refusal(self, host: str, seconds: float, cost: float | None = None) -> str | None:
        """Why a wait of `seconds` is too long, or None. `cost` is what it takes from the
        total: less than `seconds` when a running wait only grows."""
        if seconds <= SHORT_WAIT_SECONDS:
            return None
        if seconds > self._patience.longest:
            return f"exceeds the {self._patience.longest:.0f}s longest wait"
        if (seconds if cost is None else cost) > self._left[host]:
            return (
                f"does not fit in the {self._left[host]:.0f}s left of "
                f"{self._patience.total:.0f}s for long waits"
            )
        return None

    def start(self, host: str, seconds: float, why: str, cost: float | None = None) -> None:
        """Start a wait of `seconds`, or raise PauseTooLongError. The log says why a caller
        goes silent, for how long, and what is left."""
        if (refusal := self.refusal(host, seconds, cost)) is not None:
            msg = f"{host} asked for a pause: {seconds:.0f}s {refusal} ({why})"
            raise PauseTooLongError(host, msg)
        if seconds <= SHORT_WAIT_SECONDS:
            return
        self._left[host] -= seconds if cost is None else cost
        logger.warning(
            "waiting %.0fs, as %s asks (%s); %.0fs left of %.0fs for such waits",
            seconds,
            host,
            why,
            self._left[host],
            self._patience.total,
            extra={"host": host, "wait_seconds": round(seconds)},
        )


@dataclass(slots=True)
class _Pause:
    until: float
    why: str


class MemoryPace:
    """The pace of one process by itself: the rates of `source.toml`, nothing shared."""

    def __init__(self, clock: Clock, patience: Patience = SHORT_PATIENCE) -> None:
        self._clock = clock
        self._waits = Waits(patience)
        self._limiters: dict[str, HostLimiter] = {}
        self._pauses: dict[str, _Pause] = {}
        self._closed: dict[str, str] = {}
        self._waiting: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)

    @asynccontextmanager
    async def slot(self, host: str, policy: HostPolicy) -> AsyncIterator[Turn]:
        limiter = self._limiters.get(host)
        if limiter is None:
            limiter = self._limiters[host] = HostLimiter(policy, self._clock)
        async with limiter.slot():
            async with self._waiting[host]:
                await self._wait(host)
            yield Turn(rate=policy.start_per_minute)

    async def _wait(self, host: str) -> None:
        while True:
            if host in self._closed:
                raise HostClosedError(host, f"{host} is closed: {self._closed[host]}")
            pause = self._pauses.get(host)
            left = 0.0 if pause is None else pause.until - self._clock.monotonic()
            if pause is None or left <= 0:
                return
            self._waits.start(host, left, pause.why)
            await self._clock.sleep(left)

    async def answered(self, host: str, policy: HostPolicy, turn: Turn, answer: Answer) -> None:
        if answer.refused:
            self._closed[host] = answer.reason
        elif answer.retry_after:
            until = self._clock.monotonic() + answer.retry_after
            pause = self._pauses.get(host)
            if pause is None or until > pause.until:
                self._pauses[host] = _Pause(until, answer.reason)

    def refuses_wait(self, host: str, seconds: float) -> str | None:
        return self._waits.refusal(host, seconds)

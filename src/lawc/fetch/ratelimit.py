"""Per-host pacing: a token bucket, a crawl delay and a concurrency cap.

Waiting for a token happens under one lock per host, so concurrent requests queue in
order and the bucket cannot be overdrawn. The concurrency slot is held for the whole
request; the lock only while pacing.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from lawc.fetch.clock import Clock
from lawc.fetch.policy import HostPolicy

_EPSILON = 1e-9


class TokenBucket:
    """`capacity` tokens, refilled at `rate` per second; each request takes one."""

    def __init__(self, rate: float, capacity: float, clock: Clock) -> None:
        if rate <= 0:
            msg = f"rate must be positive, got {rate}"
            raise ValueError(msg)
        if capacity < 1:
            msg = f"capacity must be at least 1, got {capacity}"
            raise ValueError(msg)
        self._rate = rate
        self._capacity = float(capacity)
        self._clock = clock
        self._tokens = float(capacity)
        self._updated = clock.monotonic()

    def _refill(self) -> None:
        now = self._clock.monotonic()
        self._tokens = min(self._capacity, self._tokens + (now - self._updated) * self._rate)
        self._updated = now

    async def take(self) -> None:
        """Wait until a token is available, then take it. Not safe to call concurrently."""
        while True:
            self._refill()
            if self._tokens >= 1 - _EPSILON:
                self._tokens -= 1
                return
            await self._clock.sleep((1 - self._tokens) / self._rate)


class HostLimiter:
    """Applies one HostPolicy's pacing to every request to its host."""

    def __init__(self, policy: HostPolicy, clock: Clock) -> None:
        self._clock = clock
        self._delay = policy.crawl_delay_seconds
        self._bucket = TokenBucket(policy.rate_per_second, policy.burst, clock)
        self._slots = asyncio.Semaphore(policy.max_concurrency)
        self._pacing = asyncio.Lock()
        self._last_start: float | None = None

    @asynccontextmanager
    async def slot(self) -> AsyncIterator[None]:
        """Hold a concurrency slot, paced by the token bucket and the crawl delay."""
        async with self._slots:
            async with self._pacing:
                await self._bucket.take()
                if self._last_start is not None and self._delay > 0:
                    wait = self._last_start + self._delay - self._clock.monotonic()
                    if wait > 0:
                        await self._clock.sleep(wait)
                self._last_start = self._clock.monotonic()
            yield

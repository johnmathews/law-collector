"""Time for the fetch layer, behind a small protocol so tests can control it.

`SystemClock` is real time. `ManualClock` only moves when something sleeps on it, so
rate-limit and backoff tests are exact and instant.
"""

import asyncio
import time
from typing import Protocol


class Clock(Protocol):
    """A monotonic time source and a matching sleep."""

    def monotonic(self) -> float:
        """Seconds on a clock that never goes backwards."""
        ...

    async def sleep(self, seconds: float) -> None:
        """Wait `seconds` on this clock; zero or less returns at once."""
        ...


class SystemClock:
    """Real time: `time.monotonic` and `asyncio.sleep`."""

    def monotonic(self) -> float:
        return time.monotonic()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(max(0.0, seconds))


class ManualClock:
    """A clock that advances only by the amounts slept on it. `sleeps` records each call."""

    def __init__(self, start: float = 0.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += max(0.0, seconds)
        await asyncio.sleep(0)  # still yield, as a real sleep would

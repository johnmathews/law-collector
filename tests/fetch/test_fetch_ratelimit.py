"""Tests for the per-host limiter: token bucket, crawl delay and concurrency.

Every timing test runs on a ManualClock, whose `sleep` advances its time instantly, so
the results are exact and do not depend on the machine's speed.
"""

import asyncio
import itertools

import pytest

from lawc.fetch import HostPolicy, ManualClock, SystemClock
from lawc.fetch.ratelimit import HostLimiter, TokenBucket


async def test_manual_clock_advances_only_when_slept() -> None:
    clock = ManualClock(start=10.0)
    assert clock.monotonic() == 10.0
    await clock.sleep(2.5)
    await clock.sleep(-1)  # a negative sleep is a no-op, like asyncio.sleep
    assert clock.monotonic() == 12.5
    assert clock.sleeps == [2.5, -1]


async def test_system_clock_is_monotonic() -> None:
    clock = SystemClock()
    before = clock.monotonic()
    await clock.sleep(0)
    assert clock.monotonic() >= before


async def test_bucket_allows_a_burst_then_paces_at_the_rate() -> None:
    clock = ManualClock()
    bucket = TokenBucket(rate=2.0, capacity=3, clock=clock)
    times = []
    for _ in range(6):
        await bucket.take()
        times.append(clock.monotonic())
    assert times == [0.0, 0.0, 0.0, 0.5, 1.0, 1.5]


async def test_bucket_refills_while_idle_but_not_beyond_capacity() -> None:
    clock = ManualClock()
    bucket = TokenBucket(rate=1.0, capacity=2, clock=clock)
    await bucket.take()
    await bucket.take()
    await clock.sleep(100)  # idle for long: refills to 2, not 100
    start = clock.monotonic()
    for _ in range(3):
        await bucket.take()
    assert clock.monotonic() - start == pytest.approx(1.0)


def test_bucket_rejects_nonsense() -> None:
    with pytest.raises(ValueError, match="rate"):
        TokenBucket(rate=0, capacity=1, clock=ManualClock())
    with pytest.raises(ValueError, match="capacity"):
        TokenBucket(rate=1, capacity=0, clock=ManualClock())


async def _starts_under_concurrency(policy: HostPolicy, requests: int) -> list[float]:
    clock = ManualClock()
    limiter = HostLimiter(policy, clock)
    starts: list[float] = []

    async def one() -> None:
        async with limiter.slot():
            starts.append(clock.monotonic())
            await asyncio.sleep(0)  # let the others contend while this one is in flight

    await asyncio.gather(*(one() for _ in range(requests)))
    return starts


async def test_rate_limit_holds_under_concurrent_requests() -> None:
    policy = HostPolicy(accept="*/*", rate_per_second=2.0, burst=1, max_concurrency=10)
    starts = await _starts_under_concurrency(policy, 12)
    assert len(starts) == 12
    assert starts == sorted(starts)
    gaps = [b - a for a, b in itertools.pairwise(starts)]
    assert min(gaps) >= 0.5 - 1e-9
    # Over any window of w seconds, at most burst + rate * w requests start.
    for i, start in enumerate(starts):
        in_window = [t for t in starts[i:] if t < start + 1.0]
        assert len(in_window) <= 1 + 2


async def test_crawl_delay_spaces_starts_even_with_tokens_to_spare() -> None:
    policy = HostPolicy(
        accept="*/*", rate_per_second=100.0, burst=100, crawl_delay_seconds=3.0, max_concurrency=4
    )
    starts = await _starts_under_concurrency(policy, 4)
    assert starts == [0.0, 3.0, 6.0, 9.0]


async def test_concurrency_never_exceeds_the_limit() -> None:
    policy = HostPolicy(accept="*/*", rate_per_second=1000.0, burst=1000, max_concurrency=2)
    limiter = HostLimiter(policy, ManualClock())
    in_flight = 0
    peak = 0
    release = asyncio.Event()

    async def one() -> None:
        nonlocal in_flight, peak
        async with limiter.slot():
            in_flight += 1
            peak = max(peak, in_flight)
            await release.wait()
            in_flight -= 1

    tasks = [asyncio.create_task(one()) for _ in range(6)]
    for _ in range(10):
        await asyncio.sleep(0)
    assert in_flight == 2
    release.set()
    await asyncio.gather(*tasks)
    assert peak == 2


async def test_crawl_delay_does_not_wait_once_it_has_passed() -> None:
    clock = ManualClock()
    limiter = HostLimiter(
        HostPolicy(accept="*/*", rate_per_second=100.0, burst=10, crawl_delay_seconds=2.0), clock
    )
    async with limiter.slot():
        pass
    await clock.sleep(5)
    async with limiter.slot():
        pass
    assert clock.sleeps == [5]

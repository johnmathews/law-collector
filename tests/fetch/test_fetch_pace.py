"""The pace in memory (`MemoryPace`): what one process does by itself, without Postgres.

`tests/fetch/test_shared_pace.py` tests the pace that processes share."""

import asyncio

import pytest

from lawc.fetch import HostPolicy, ManualClock
from lawc.fetch.errors import FetchStoppedError, HostClosedError, PauseTooLongError
from lawc.fetch.pace import RUN_PATIENCE, SHORT_PATIENCE, Answer, MemoryPace, Patience
from lawc.fetch.result import FetchOutcome

HOST = "portal.example.test"
POLICY = HostPolicy(accept="*/*", rate_per_second=1000, burst=1000, max_concurrency=10)


def answer(status: int | None = 503, **changes: object) -> Answer:
    fields: dict[str, object] = {
        "url": f"https://{HOST}/a",
        "status": status,
        "outcome": FetchOutcome.ERROR,
        "reason": f"HTTP {status}",
    }
    return Answer(**{**fields, **changes})  # type: ignore[arg-type]


async def ask(pace: MemoryPace, reply: Answer | None = None) -> None:
    async with pace.slot(HOST, POLICY) as turn:
        await pace.answered(HOST, POLICY, turn, reply or answer(200, outcome=FetchOutcome.OK))


def test_a_run_waits_an_hour_and_three_hours_in_all_and_a_command_a_minute() -> None:
    assert Patience(longest=3600, total=10800) == RUN_PATIENCE
    assert Patience(longest=60, total=0) == SHORT_PATIENCE


async def test_a_pause_is_waited_out_before_the_next_request() -> None:
    clock = ManualClock()
    pace = MemoryPace(clock, RUN_PATIENCE)
    await ask(pace, answer(retry_after=1800.0))
    assert clock.sleeps == []
    await ask(pace)
    await ask(pace)
    assert clock.sleeps == [1800.0]


async def test_a_pause_longer_than_the_longest_wait_stops_the_caller_before_a_request() -> None:
    clock = ManualClock()
    pace = MemoryPace(clock, RUN_PATIENCE)
    await ask(pace, answer(retry_after=3601.0))
    with pytest.raises(PauseTooLongError, match="3601s exceeds the 3600s") as caught:
        await ask(pace)
    assert isinstance(caught.value, FetchStoppedError)
    assert caught.value.host == HOST
    assert clock.sleeps == []


async def test_the_long_waits_of_one_caller_have_a_total() -> None:
    clock = ManualClock()
    pace = MemoryPace(clock, Patience(longest=3600, total=4000))
    await ask(pace, answer(retry_after=3000.0))
    await ask(pace, answer(retry_after=60.0))
    await ask(pace, answer(retry_after=1200.0))  # the 60 s left the total alone: 1000 s are left
    with pytest.raises(PauseTooLongError, match="1000s left of 4000s"):
        await ask(pace)
    assert clock.sleeps == [3000.0, 60.0]


async def test_requests_that_wait_for_the_same_pause_use_the_total_once() -> None:
    clock = ManualClock()
    pace = MemoryPace(clock, Patience(longest=3600, total=3600))
    await ask(pace, answer(retry_after=3600.0))
    await asyncio.gather(*(ask(pace) for _ in range(5)))
    assert clock.sleeps == [3600.0]


async def test_a_shorter_pause_never_shortens_a_longer_one() -> None:
    clock = ManualClock()
    pace = MemoryPace(clock, RUN_PATIENCE)
    await ask(pace, answer(retry_after=1800.0))
    async with asyncio.timeout(1):
        first = pace.slot(HOST, POLICY)
        async with first as turn:
            await pace.answered(HOST, POLICY, turn, answer(retry_after=900.0))
            await pace.answered(HOST, POLICY, turn, answer(retry_after=5.0))
    await ask(pace)
    assert clock.sleeps == [1800.0, 900.0]


@pytest.mark.parametrize("bot_check", [True, False], ids=["a bot check", "a 403"])
async def test_a_refusal_closes_the_host_for_this_caller(bot_check: bool) -> None:
    pace = MemoryPace(ManualClock(), RUN_PATIENCE)
    refused = answer(403, outcome=FetchOutcome.BLOCKED, reason="no entry", bot_check=bot_check)
    await ask(pace, refused)
    with pytest.raises(HostClosedError, match="no entry") as caught:
        await ask(pace)
    assert isinstance(caught.value, FetchStoppedError)
    async with pace.slot("other.example.test", POLICY):
        pass  # another host is not touched


@pytest.mark.parametrize("bad", [(3600, 0), (3600, 3599), (float("inf"), float("inf")), (-1, 0)])
def test_a_patience_must_be_one_that_works(bad: tuple[float, float]) -> None:
    with pytest.raises(ValueError, match="patience"):
        Patience(*bad)

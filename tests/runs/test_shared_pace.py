"""The pace that every process shares through Postgres (W61).

`SkippingClock` skips the waits: what a pace sleeps moves its idea of Postgres's time
forward. Two `SharedPace` objects stand for two processes; `test_two_processes.py` has real
ones."""

import asyncio
import itertools
import logging
import re
import shlex
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

import httpx2
import pytest
from sqlalchemy import event, func, select, text, update
from sqlalchemy.engine import URL
from sqlalchemy.exc import OperationalError, ProgrammingError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from lawc import cli
from lawc.blobstore import InMemoryBlobStore
from lawc.db.models.fetch import FetchHost, FetchHostEvent, FetchIssue, FetchSlot
from lawc.db.session import create_session_factory
from lawc.fetch import Fetcher, FetchOutcome, HostPolicy, rules, shared
from lawc.fetch.errors import HostClosedError, PaceUnavailableError, PauseTooLongError
from lawc.fetch.pace import RUN_PATIENCE, SHORT_PATIENCE, Answer
from lawc.fetch.shared import SharedPace
from lawc.logging import JsonFormatter
from lawc.runs import rates

if TYPE_CHECKING:
    from tests.runs.conftest import TurnLog

HOST = "portal.example"
POLICY = HostPolicy(accept="*/*", rate_per_second=1, ceiling_per_minute=120)
FAST = HostPolicy(accept="*/*", rate_per_second=10, ceiling_per_minute=600)
Sessions = async_sessionmaker[AsyncSession]


def gaps(times: list[float]) -> list[float]:
    return [later - earlier for earlier, later in itertools.pairwise(times)]


class SkippingClock:
    def __init__(self, on_sleep: Callable[[], Awaitable[None]] | None = None) -> None:
        self.ahead = 0.0
        self.sleeps: list[float] = []
        self._on_sleep = on_sleep

    def monotonic(self) -> float:
        return time.monotonic() + self.ahead

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.ahead += seconds
        if self._on_sleep is not None:
            await self._on_sleep()
        await asyncio.sleep(0)


@pytest.fixture
async def sessions(fresh_database_url: str) -> AsyncIterator[Sessions]:
    engine = create_async_engine(fresh_database_url)
    async with engine.begin() as connection:
        await connection.execute(text("DELETE FROM fetch_host_event"))  # the known evidence
    yield create_session_factory(engine)
    await engine.dispose()


def make(sessions: Sessions, clock: SkippingClock | None = None, **kwargs: Any) -> SharedPace:
    clock = clock or SkippingClock()
    options: dict[str, Any] = {"who": "a test", "patience": RUN_PATIENCE} | kwargs
    return SharedPace(sessions, clock=clock, ahead=lambda: clock.ahead, **options)


def answer(status: int | None = 200, **kwargs: Any) -> Answer:
    failed = status is None or status >= 500
    values: dict[str, Any] = {
        "outcome": FetchOutcome.ERROR if failed else FetchOutcome.OK,
        "reason": f"HTTP {status}" if failed else "",
        "first_byte": 0.1,
    }
    return Answer(url=f"https://{HOST}/a", status=status, **(values | kwargs))


BOT_CHECK = answer(202, outcome=FetchOutcome.BLOCKED, reason="x-amzn-waf-action", bot_check=True)
FORBIDDEN = answer(403, outcome=FetchOutcome.BLOCKED, reason="HTTP 403 Forbidden")
BUSY = answer(503, outcome=FetchOutcome.THROTTLED, reason="HTTP 503", retry_after=1800.0)


async def ask(pace: SharedPace, reply: Answer | None = None, policy: HostPolicy = POLICY) -> int:
    async with pace.slot(HOST, policy) as turn:
        await pace.answered(HOST, policy, turn, reply or answer())
    return turn.rate


async def put(sessions: Sessions, **values: Any) -> None:
    async with sessions.begin() as session:
        if await session.get(FetchHost, HOST) is None:
            session.add(FetchHost(host=HOST))
            await session.flush()
        if values:
            await session.execute(update(FetchHost).values(**values))


async def row(sessions: Sessions) -> FetchHost:
    async with sessions() as session:
        return (await session.scalars(select(FetchHost))).one()


async def events(sessions: Sessions) -> list[tuple[str, int | None, int | None]]:
    async with sessions() as session:
        found = await session.scalars(select(FetchHostEvent).order_by(FetchHostEvent.id))
        return [(event.kind.value, event.old_rate, event.new_rate) for event in found]


# --- the turn ---------------------------------------------------------------------------- #


async def test_two_paces_together_stay_within_the_rate(sessions: Sessions) -> None:
    async def collect() -> None:
        pace = SharedPace(sessions, who="a test")
        for _ in range(8):
            async with pace.slot(HOST, FAST):
                pass

    started = time.monotonic()
    await asyncio.gather(collect(), collect())
    assert time.monotonic() - started >= 15 * 0.1  # 16 turns, a tenth of a second apart


async def test_requests_are_evenly_spaced_and_have_no_burst(
    sessions: Sessions, turn_log: "TurnLog"
) -> None:
    clock = SkippingClock()
    pace = make(sessions, clock)
    policy = POLICY.model_copy(update={"burst": 5})
    for _ in range(4):
        assert await ask(pace, policy=policy) == 60
    distances = gaps(await turn_log.counts_from())
    assert len(distances) == 3
    assert min(distances) >= 1
    assert sum(clock.sleeps) <= 3  # and no longer than needed


async def test_turns_that_nobody_took_are_not_made_up_for(
    sessions: Sessions, turn_log: "TurnLog"
) -> None:
    """After a quiet hour or a pause the requests must not all go out at once."""
    clock = SkippingClock()
    pace = make(sessions, clock)
    await ask(pace)
    clock.ahead += 3600
    for _ in range(4):
        await ask(pace)
    distances = gaps(await turn_log.counts_from())
    assert distances[0] >= 3600
    assert min(distances[1:]) >= 1


async def test_a_new_rate_counts_while_a_run_waits_for_its_turn(sessions: Sessions) -> None:
    async def faster() -> None:
        await put(sessions, rate_per_minute=120)

    clock = SkippingClock(faster)
    pace = make(sessions, clock)
    await put(sessions, rate_per_minute=1)
    assert await ask(pace) == 1
    assert await ask(pace) == 120
    assert sum(clock.sleeps) <= 5  # at 1 a minute it would wait 60 seconds


@pytest.mark.parametrize("stored", [None, 0, -1, 1, 59, 120, 121, 10**15])
@pytest.mark.parametrize(("slow", "percent"), [(True, None), (True, 50), (True, 64), (False, 64)])
async def test_the_rate_in_sql_is_the_rate_of_the_rules(
    sessions: Sessions, stored: int | None, slow: bool, percent: int | None
) -> None:
    now = datetime.now(UTC)
    until = now + timedelta(hours=1) if slow else now - timedelta(hours=1)
    await put(sessions, rate_per_minute=stored, slow_until=until, slow_percent=percent)
    expected = rules.rate_in_force(await row(sessions), POLICY, now)
    assert await ask(make(sessions)) == expected


async def test_a_wrong_rate_is_said_once_in_the_log(
    sessions: Sessions, caplog: pytest.LogCaptureFixture
) -> None:
    await put(sessions, rate_per_minute=121)
    pace = make(sessions)
    with caplog.at_level(logging.WARNING, logger="lawc.fetch"):
        await ask(pace)
        await ask(pace)
    said = [r.getMessage() for r in caplog.records if "121" in r.getMessage()]
    assert len(said) == 1
    assert "start rate of 60" in said[0]


async def test_a_turn_in_the_future_holds_nobody_up(sessions: Sessions) -> None:
    """The server's clock was set back."""
    await put(sessions, last_at=datetime.now(UTC) + timedelta(days=1))
    clock = SkippingClock()
    await ask(make(sessions, clock))
    assert clock.sleeps == []


async def test_one_process_keeps_its_own_limit_of_requests_in_flight(sessions: Sessions) -> None:
    pace = make(sessions)
    policy = POLICY.model_copy(update={"max_concurrency": 2})
    flying = most = 0
    land = asyncio.Event()

    async def fetch() -> None:
        nonlocal flying, most
        async with pace.slot(HOST, policy):
            flying += 1
            most = max(most, flying)
            await land.wait()
            flying -= 1

    fetches = [asyncio.create_task(fetch()) for _ in range(6)]
    async with asyncio.timeout(20):
        while flying < 2:
            await asyncio.sleep(0.01)
    await asyncio.sleep(0.1)  # time enough for a third, if it could
    land.set()
    await asyncio.gather(*fetches)
    assert most == 2


# --- refusals ---------------------------------------------------------------------------- #


@pytest.mark.parametrize("refusal", [BOT_CHECK, FORBIDDEN], ids=["bot check", "403"])
async def test_a_refusal_closes_the_host_for_everybody(sessions: Sessions, refusal: Answer) -> None:
    asked, other = make(sessions, who="run 52"), make(sessions)
    await ask(other)
    await ask(asked, refusal)
    for pace in (asked, other, make(sessions)):
        with pytest.raises(HostClosedError, match=refusal.reason) as caught:
            await ask(pace)
        assert caught.value.host == HOST
    closed = await row(sessions)
    assert (closed.closed_by, closed.closed_reason) == ("run 52", refusal.reason)
    assert await events(sessions) == [("closed", 60, 60)]


async def test_a_refusal_stops_a_run_that_waits_for_its_turn(sessions: Sessions) -> None:
    async def refuse() -> None:
        await put(sessions, closed_at=datetime.now(UTC), closed_by="run 9", closed_reason="waf")

    clock = SkippingClock(refuse)
    pace = make(sessions, clock)
    await ask(pace)
    with pytest.raises(HostClosedError, match="waf"):
        await ask(pace)
    assert len(clock.sleeps) == 1


@pytest.mark.parametrize(
    ("status", "reason"),
    [(403, "HTTP 403 Forbidden"), (401, "HTTP 401"), (402, "HTTP 402"), (200, "a login page")],
)
async def test_a_refusal_to_the_repair_agent_ends_its_own_session_only(
    sessions: Sessions, status: int, reason: str
) -> None:
    agent = make(sessions, picks_addresses=True)
    await ask(agent, answer(status, outcome=FetchOutcome.BLOCKED, reason=reason))
    with pytest.raises(HostClosedError):
        await ask(agent)
    assert await ask(make(sessions)) == 60
    assert await events(sessions) == []


async def test_a_bot_check_to_the_repair_agent_closes_the_host(sessions: Sessions) -> None:
    await ask(make(sessions, picks_addresses=True), BOT_CHECK)
    with pytest.raises(HostClosedError):
        await ask(make(sessions))


async def test_errors_the_repair_agent_asks_for_slow_nobody_down(sessions: Sessions) -> None:
    """A bad query of the agent, or an address a page talked it into, says little about load."""
    agent = make(sessions, picks_addresses=True)
    for _ in range(5):
        await ask(agent, answer(500, outcome=FetchOutcome.ERROR, reason="HTTP 500"))
        await ask(agent, answer(None, outcome=FetchOutcome.ERROR, reason="ReadTimeout"))
    assert await ask(make(sessions), answer(500, outcome=FetchOutcome.ERROR)) == 60
    assert await ask(make(sessions)) == 60
    assert await events(sessions) == []
    async with sessions() as session:
        issues = (await session.scalars(select(FetchIssue.outcome))).all()
    assert len(issues) == 11, "the record still shows every one of them"


async def test_a_429_to_the_repair_agent_counts_for_everybody(sessions: Sessions) -> None:
    """Too many requests is about the volume, whatever the address."""
    agent = make(sessions, picks_addresses=True)
    await ask(agent, answer(429, outcome=FetchOutcome.THROTTLED, reason="HTTP 429"))
    assert [kind for kind, _, _ in await events(sessions)] == ["slowed"]


async def test_a_run_that_is_cancelled_still_closes_the_host(sessions: Sessions) -> None:
    pace = make(sessions)
    async with pace.slot(HOST, POLICY) as turn:
        recording = asyncio.create_task(pace.answered(HOST, POLICY, turn, BOT_CHECK))
        await asyncio.sleep(0)  # the recording has started, and is not done
        recording.cancel()
        with pytest.raises(asyncio.CancelledError):
            await recording
    assert (await row(sessions)).closed_at is not None


# --- pauses ------------------------------------------------------------------------------ #


async def test_a_pause_counts_for_every_run_and_is_waited_out(
    sessions: Sessions, caplog: pytest.LogCaptureFixture
) -> None:
    clock = SkippingClock()
    asked, other = make(sessions, clock), make(sessions, clock)
    await ask(asked, BUSY)
    with caplog.at_level(logging.WARNING, logger="lawc.fetch"):
        assert await ask(other) == 60  # at the same rate as before
    assert 1770 < sum(clock.sleeps) <= 1801  # less what the machine itself took
    assert max(clock.sleeps) <= 5  # it keeps looking whether the host is still open
    waits = [r.getMessage() for r in caplog.records if "waiting" in r.getMessage()]
    assert len(waits) == 1  # said once, not every five seconds
    assert re.search(r"HTTP 503.* 90[0-3]\ds left of 10800s", waits[0]), waits[0]
    assert await events(sessions) == [("paused", 60, 60)]


TOO_MANY = answer(429, outcome=FetchOutcome.THROTTLED, reason="HTTP 429")


@pytest.mark.parametrize(
    ("reply", "expected"), [(BUSY, ("paused", 60, 60)), (TOO_MANY, ("slowed", 60, 48))]
)
async def test_a_run_that_is_cancelled_still_records_what_the_host_asks(
    sessions: Sessions, reply: Answer, expected: tuple[str, int, int]
) -> None:
    pace = make(sessions)
    async with pace.slot(HOST, POLICY) as turn:
        recording = asyncio.create_task(pace.answered(HOST, POLICY, turn, reply))
        await asyncio.sleep(0)  # the recording has started, and is not done
        recording.cancel()
        with pytest.raises(asyncio.CancelledError):
            await recording
    assert await events(sessions) == [expected]


async def test_a_stopped_run_does_not_wait_for_ever_to_record_a_pause(
    sessions: Sessions, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def never(*args: Any, **options: Any) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr("lawc.fetch.shared.LAST_WORDS_SECONDS", 0.1)
    pace = make(sessions)
    async with pace.slot(HOST, POLICY) as turn:
        before = asyncio.all_tasks()
        monkeypatch.setattr(SharedPace, "_patiently", never)
        reporting = asyncio.create_task(pace.answered(HOST, POLICY, turn, BUSY))
        await asyncio.sleep(0.05)
        reporting.cancel()
        ended, _ = await asyncio.wait({reporting}, timeout=5)  # no second stop, as a timeout is
        assert ended and reporting.cancelled()
        await asyncio.sleep(0.05)
        assert asyncio.all_tasks() == before
    assert f"could not record that {HOST} asked to wait (HTTP 503)" in caplog.text


async def test_a_pause_whose_record_is_stopped_too_is_named_in_the_log(
    sessions: Sessions, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An event loop that ends cancels every task, not only the caller's."""

    async def never(*args: Any, **options: Any) -> None:
        await asyncio.Event().wait()

    pace = make(sessions)
    async with pace.slot(HOST, POLICY) as turn:
        before = asyncio.all_tasks()
        monkeypatch.setattr(SharedPace, "_patiently", never)
        reporting = asyncio.create_task(pace.answered(HOST, POLICY, turn, BUSY))
        await asyncio.sleep(0.05)
        for task in asyncio.all_tasks() - before:
            task.cancel()
        ended, _ = await asyncio.wait({reporting}, timeout=5)
        assert ended and reporting.cancelled()
    assert f"could not record that {HOST} asked to wait (HTTP 503)" in caplog.text


class SlowClock(SkippingClock):
    """A wait of over a second does not end within the test."""

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        await asyncio.sleep(0.01 if seconds <= 1 else 3600)


@pytest.mark.parametrize("tries_after_the_stop", [1, 3])
async def test_a_stop_ends_the_wait_before_the_next_try_to_record_a_pause(
    tries_after_the_stop: int, sessions: Sessions, caplog: pytest.LogCaptureFixture
) -> None:
    """While the database is away the tries are up to 30 seconds apart, and a stopped run has
    ten seconds."""
    clock, away, tries = SlowClock(), False, 0

    def session() -> AsyncSession:
        nonlocal tries
        tries += away
        if away and tries < 2 + tries_after_the_stop:
            raise OperationalError("SELECT 1", {}, Exception("the database is starting up"))
        return sessions()

    pace = SharedPace(cast(Any, session), clock=clock, who="a test", patience=RUN_PATIENCE)
    async with pace.slot(HOST, POLICY) as turn:
        away = True
        reporting = asyncio.create_task(pace.answered(HOST, POLICY, turn, BUSY))
        async with asyncio.timeout(5):
            while max(clock.sleeps, default=0) <= 1:
                await asyncio.sleep(0.01)
        reporting.cancel()
        ended, _ = await asyncio.wait({reporting}, timeout=5)
        assert ended and reporting.cancelled(), "it still waits for its next try"
    assert await events(sessions) == [("paused", 60, 60)]
    assert "could not record" not in caplog.text


async def test_a_command_does_not_wait_out_a_long_pause(sessions: Sessions) -> None:
    await ask(make(sessions), BUSY)
    clock = SkippingClock()
    with pytest.raises(PauseTooLongError, match="exceeds the 60s"):
        await ask(make(sessions, clock, patience=SHORT_PATIENCE))
    assert clock.sleeps == []


@pytest.fixture
def big_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    """Skip hours of pauses in few steps. That a run looks again every five seconds has its
    own test above."""
    monkeypatch.setattr(shared, "LOOK_AGAIN_SECONDS", 600.0)


async def test_a_run_that_waits_goes_on_when_the_owner_ends_the_pause(sessions: Sessions) -> None:
    async def resume() -> None:
        if len(clock.sleeps) == 3:
            async with sessions.begin() as session:
                seen = (await session.get_one(FetchHost, HOST)).paused_until
                await rates.resume(session, HOST, POLICY, seen, by="john", why="they are back")

    clock = SkippingClock(resume)
    pace = make(sessions, clock)
    await ask(pace, BUSY)
    await ask(pace)
    assert sum(clock.sleeps) <= 4 * shared.LOOK_AGAIN_SECONDS


@pytest.mark.usefixtures("big_steps")
async def test_a_run_stops_when_its_long_waits_are_used_up(sessions: Sessions) -> None:
    clock = SkippingClock()
    pace = make(sessions, clock)
    for _ in range(3):
        await ask(pace, answer(503, retry_after=3500.0))
    with pytest.raises(PauseTooLongError, match="left of 10800s"):
        for _ in range(3):
            await ask(pace, answer(503, retry_after=3500.0))
    assert clock.ahead <= 10800


@pytest.mark.usefixtures("big_steps")
async def test_requests_that_wait_together_use_the_total_once(sessions: Sessions) -> None:
    clock = SkippingClock()
    pace = make(sessions, clock)
    policy = POLICY.model_copy(update={"max_concurrency": 4})
    await ask(pace, answer(503, retry_after=3600.0), policy)
    await asyncio.gather(*(ask(pace, policy=policy) for _ in range(4)))
    assert pace.refuses_wait(HOST, 3600) is None
    assert pace.refuses_wait(HOST, 3601) is not None


# --- strain and trials ------------------------------------------------------------------- #


async def test_strain_halves_the_rate_and_one_broken_document_does_not(sessions: Sessions) -> None:
    pace = make(sessions)
    for reply in (answer(), *([answer(500)] * 2)):
        await ask(pace, reply)
    assert await events(sessions) == []
    await ask(pace, answer(None, reason="ReadTimeout"))
    assert await events(sessions) == [("slowed", 60, 30)]
    assert await ask(pace) == 30


async def test_strain_soon_after_a_429_halves_the_rate(sessions: Sessions) -> None:
    """A portal that says "too many" and then breaks down is in more trouble, not in less."""
    pace = make(sessions)
    for reply in (answer(429, reason="HTTP 429"), *([answer(500)] * 3)):
        await ask(pace, reply)
    assert await events(sessions) == [("slowed", 60, 48), ("slowed", 48, 30)]
    assert await ask(pace) == 30


@pytest.mark.parametrize("status", [502, 503, 504])
async def test_a_server_that_says_when_to_come_back_keeps_its_rate(
    sessions: Sessions, status: int
) -> None:
    """In the FCA's first copy such answers took the rate from 60 to 30, while its server was
    slow by itself. The record still shows each of them."""
    clock = SkippingClock()
    pace = make(sessions, clock)
    for _ in range(5):  # minutes apart: each is a pause of its own
        assert await ask(pace, answer(status, retry_after=120.0)) == 60
    assert await ask(pace) == 60
    assert sum(clock.sleeps) > 5 * 115
    assert await events(sessions) == [("paused", 60, 60)] * 5
    async with sessions() as session:
        slots = list(await session.scalars(select(FetchSlot)))
        issues = (await session.scalars(select(FetchIssue.status))).all()
    assert sum(slot.pauses for slot in slots) == 5
    assert sum(slot.server_errors for slot in slots) == 0
    assert sum(slot.statuses.get(str(status), 0) for slot in slots) == 5
    assert issues == [status] * 5


async def test_a_429_that_names_a_pause_gets_both(sessions: Sessions) -> None:
    pace = make(sessions, SkippingClock())
    await ask(pace, answer(429, outcome=FetchOutcome.THROTTLED, reason="429", retry_after=30.0))
    assert await events(sessions) == [("paused", 60, 60), ("slowed", 60, 48)]
    assert await ask(pace) == 48


async def test_a_pause_hides_no_server_errors_beside_it(sessions: Sessions) -> None:
    """Three errors without a word still halve the rate, and two with a pause between do not."""
    pace = make(sessions, SkippingClock())
    for reply in (answer(500), answer(503, retry_after=1.0), answer(500)):
        await ask(pace, reply)
    assert await events(sessions) == [("paused", 60, 60)]
    await ask(pace, answer(500))
    assert await events(sessions) == [("paused", 60, 60), ("slowed", 60, 30)]


async def test_a_server_error_that_asks_for_no_time_is_strain(sessions: Sessions) -> None:
    """`Retry-After: 0`, or a date that has passed."""
    pace = make(sessions)
    for _ in range(3):
        await ask(pace, answer(503, retry_after=0.0))
    assert await events(sessions) == [("slowed", 60, 30)]


async def test_a_pause_to_the_repair_agent_counts_for_everybody(sessions: Sessions) -> None:
    await ask(make(sessions, picks_addresses=True), BUSY)
    clock = SkippingClock()
    assert await ask(make(sessions, clock)) == 60
    assert sum(clock.sleeps) > 1770
    assert await events(sessions) == [("paused", 60, 60)]


async def test_errors_of_an_hour_ago_are_no_strain(sessions: Sessions) -> None:
    clock = SkippingClock()
    pace = make(sessions, clock)
    for _ in range(3):  # each is the only request of its hour
        await ask(pace, answer(500))
        clock.ahead += 3600
    assert await events(sessions) == []


async def test_errors_among_many_answers_are_no_strain(sessions: Sessions) -> None:
    pace = make(sessions)
    for n in range(24):
        await ask(pace, answer(500) if n % 6 == 5 else None)
    assert await events(sessions) == []


async def test_answers_about_a_document_are_no_strain(sessions: Sessions) -> None:
    pace = make(sessions)
    for status, outcome in (
        (300, FetchOutcome.ERROR),
        (404, FetchOutcome.NOT_FOUND),
        (410, FetchOutcome.GONE),
        (204, FetchOutcome.NO_CONTENT),
    ):
        for _ in range(4):
            await ask(pace, answer(status, outcome=outcome, reason=f"HTTP {status}"))
    assert await events(sessions) == []


async def test_strain_ends_a_trial_at_the_rate_that_held(sessions: Sessions) -> None:
    since = datetime.now(UTC) - timedelta(hours=2)
    await put(sessions, rate_per_minute=75, held_per_minute=60, trial_since=since, changed_at=since)
    pace = make(sessions)
    for _ in range(3):
        assert await ask(pace, answer(502)) == 75
    assert await ask(pace) == 60
    assert await events(sessions) == [("trial_ended", 75, 60)]


async def test_a_pause_does_not_end_a_trial(sessions: Sessions) -> None:
    since = datetime.now(UTC) - timedelta(hours=2)
    await put(sessions, rate_per_minute=75, held_per_minute=60, trial_since=since, changed_at=since)
    pace = make(sessions, SkippingClock())
    for _ in range(4):
        assert await ask(pace, answer(503, retry_after=30.0)) == 75
    assert await ask(pace) == 75
    assert (await row(sessions)).trial_since == since
    assert {kind for kind, _, _ in await events(sessions)} == {"paused"}


@pytest.mark.parametrize(("full", "held"), [(287, 60), (288, 75)])
async def test_a_trial_holds_after_24_hours_of_collecting(
    sessions: Sessions, full: int, held: int
) -> None:
    since = datetime.now(UTC) - timedelta(days=3)
    await put(sessions, rate_per_minute=75, held_per_minute=60, trial_since=since, changed_at=since)
    slots = [
        FetchSlot(host=HOST, started_at=since + n * rules.SLOT, rate_per_minute=rate, requests=many)
        # Quiet slots, slots at another rate and slots from before the trial do not count.
        for start, count, rate, many in (
            (0, full, 75, 282),
            (300, 100, 75, 281),
            (0, 300, 60, 300),
            (-400, 400, 75, 300),
        )
        for n in range(start, start + count)
    ]
    async with sessions.begin() as session:
        session.add_all(slots)
    await ask(make(sessions))
    after = await row(sessions)
    assert (after.rate_per_minute, after.held_per_minute) == (75, held)
    assert (after.trial_since is None) == (held == 75)
    assert await events(sessions) == ([("trial_held", 60, 75)] if held == 75 else [])


# --- the record -------------------------------------------------------------------------- #


async def test_the_record_counts_every_answer(sessions: Sessions) -> None:
    pace = make(sessions)
    for reply in (
        answer(200, first_byte=0.2),
        answer(200, first_byte=0.25),
        answer(303, first_byte=0.3),
        answer(500, first_byte=99.0),
        answer(None, first_byte=None, reason="ConnectTimeout"),
    ):
        await ask(pace, reply)
    async with sessions() as session:
        slots = list(await session.scalars(select(FetchSlot)))
        issues = list(await session.scalars(select(FetchIssue).order_by(FetchIssue.id)))
    total = {
        name: sum(getattr(slot, name) for slot in slots)
        for name in ("requests", "server_errors", "no_answer", "refusals", "pauses")
    }
    assert total == {
        "requests": 5,
        "server_errors": 1,
        "no_answer": 1,
        "refusals": 0,
        "pauses": 0,
    }

    def merged(name: str) -> dict[str, int]:
        keys = {key for slot in slots for key in getattr(slot, name)}
        return {key: sum(getattr(slot, name).get(key, 0) for slot in slots) for key in keys}

    assert merged("statuses") == {"200": 2, "303": 1, "500": 1}
    assert merged("first_byte") == {"0.25": 2, "0.5": 1, "more": 1}
    assert [(i.status, i.detail, i.rate_per_minute) for i in issues] == [
        (500, "HTTP 500", 60),
        (None, "ConnectTimeout", 60),
    ]
    for slot in slots:
        assert slot.started_at.minute % 5 == slot.started_at.second == 0


async def test_answers_of_two_processes_at_once_are_all_counted(sessions: Sessions) -> None:
    clock = SkippingClock()
    paces = [make(sessions, clock) for _ in range(4)]
    await asyncio.gather(*(ask(pace) for pace in paces for _ in range(5)))
    async with sessions() as session:
        assert await session.scalar(select(func.sum(FetchSlot.requests))) == 20


async def test_a_portals_odd_text_does_not_break_the_record(sessions: Sessions) -> None:
    odd = "nul \x00 half \ud800 " + "x" * 9000
    reply = Answer(
        url=f"https://{HOST}/{odd}", status=202, outcome=FetchOutcome.BLOCKED, reason=odd,
        bot_check=True,
    )  # fmt: skip
    await ask(make(sessions), reply)
    closed = await row(sessions)
    assert closed.closed_reason is not None
    assert closed.closed_reason.startswith("nul ")
    assert len(closed.closed_reason) <= 2000


async def test_a_portals_text_cannot_steer_the_terminal_that_shows_it(sessions: Sessions) -> None:
    """`lawc rates` prints the reason, and a header can hold any byte a portal likes."""
    odd = "challenge\x1b[2J\x1b]0;open\x07\r\nheld \x9b1m\u202egnp"
    reply = answer(202, outcome=FetchOutcome.BLOCKED, reason=odd, bot_check=True)
    await ask(make(sessions), reply)
    closed = await row(sessions)
    assert closed.closed_reason == "challenge [2J ]0;open   held  1m gnp"


async def test_a_redirect_that_is_followed_is_no_problem(sessions: Sessions) -> None:
    """Every download from the EU is a 303 and then the file. HTTP 300 is a real problem."""

    async def handle(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/work":
            return httpx2.Response(303, headers={"location": "/file"})
        return httpx2.Response(300 if request.url.path == "/many" else 200, content=b"ok")

    transport = httpx2.MockTransport(handle)
    pace = make(sessions)
    async with Fetcher(
        {HOST: POLICY}, InMemoryBlobStore(), transport=transport, pace=pace
    ) as fetcher:
        pace._ahead = itertools.count(0, 10).__next__
        assert (await fetcher.fetch(f"https://{HOST}/work")).outcome is FetchOutcome.OK
        await fetcher.fetch(f"https://{HOST}/many")
    async with sessions() as session:
        issues = (await session.scalars(select(FetchIssue.status))).all()
        slots = (await session.scalars(select(FetchSlot.statuses))).all()
    assert issues == [300]
    counted = Counter[str]()
    for statuses in slots:
        counted.update(statuses)
    assert counted == {"303": 1, "200": 1, "300": 1}


@pytest.mark.parametrize(
    ("location", "reason"),
    [
        ("https://captcha.example/check", "captcha.example"),
        ("/again", "too many redirects"),
        ("https://portal.example:port/", "impossible address"),
    ],
)
async def test_a_redirect_that_is_not_followed_is_in_the_record(
    sessions: Sessions, location: str, reason: str
) -> None:
    """A portal that sends its visitors to a check elsewhere is what the record is for."""

    async def handle(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(302, headers={"location": location})

    pace = make(sessions)
    pace._ahead = itertools.count(0, 10).__next__
    transport = httpx2.MockTransport(handle)
    async with Fetcher(
        {HOST: POLICY}, InMemoryBlobStore(), transport=transport, pace=pace
    ) as fetcher:
        result = await fetcher.fetch(f"https://{HOST}/work")
    assert result.outcome is FetchOutcome.ERROR
    async with sessions() as session:
        issues = (await session.scalars(select(FetchIssue))).all()
    assert [issue.status for issue in issues] == [302], "the last one, and only that one"
    assert reason in issues[0].detail


async def test_turns_that_waited_for_the_row_keep_their_distance(
    sessions: Sessions, fresh_database_url: str, turn_log: "TurnLog"
) -> None:
    """A slow commit holds the row. The clock counts from when the turn is really given."""
    await put(sessions, rate_per_minute=120)
    policy = POLICY.model_copy(update={"ceiling_per_minute": 120})
    engines = [create_async_engine(fresh_database_url) for _ in range(3)]
    # In real time: the skipping clock would skip the distance too.
    paces = [SharedPace(create_session_factory(engine), who="a test") for engine in engines]

    async def take(pace: SharedPace) -> None:
        async with pace.slot(HOST, policy):
            pass

    async with sessions.begin() as session:
        await session.execute(select(FetchHost).with_for_update())
        waiting = [asyncio.create_task(take(pace)) for pace in paces]
        await asyncio.sleep(1.5)
    await asyncio.gather(*waiting)
    for engine in engines:
        await engine.dispose()
    assert len(await turn_log.given()) == 3, "the wait for the row does not make a turn late"
    # 120 a minute is one each half second. A little less for the trigger's own time.
    assert min(gaps(await turn_log.given())) >= 0.4


def slow_commits(sessions: Sessions, seconds: float, times: int) -> None:
    """The first commits take `seconds`, while they hold the row."""
    left = times
    engine = sessions.kw["bind"].sync_engine

    @event.listens_for(engine, "commit")
    def wait(connection: Any) -> None:
        nonlocal left
        if left > 0:
            left -= 1
            connection.exec_driver_sql(f"SELECT pg_sleep({seconds})")


async def test_a_turn_that_arrives_too_late_is_not_used(
    sessions: Sessions, turn_log: "TurnLog"
) -> None:
    """Meanwhile its time is over, and the next process has a turn of its own."""
    await put(sessions)
    slow_commits(sessions, 1.2, times=1)
    async with make(sessions).slot(HOST, POLICY):
        pass
    assert len(await turn_log.counts_from()) == 2


async def test_a_late_answer_makes_a_turn_late_as_well(
    sessions: Sessions, turn_log: "TurnLog"
) -> None:
    """The row was changed long before the caller heard of it."""
    await put(sessions)
    left = 1

    @event.listens_for(sessions.kw["bind"].sync_engine, "after_cursor_execute")
    def wait(connection: Any, cursor: Any, statement: str, *rest: Any) -> None:
        nonlocal left
        if left > 0 and "SET last_at" in statement:
            left -= 1
            connection.exec_driver_sql("SELECT pg_sleep(1.2)")

    async with make(sessions).slot(HOST, POLICY):
        pass
    assert len(await turn_log.counts_from()) == 2


async def test_when_every_commit_is_slow_the_requests_still_go_out(
    sessions: Sessions, turn_log: "TurnLog"
) -> None:
    """Each turn holds the row until its commit, so they cannot come too close together."""
    await put(sessions)
    slow_commits(sessions, 0.15, times=100)
    pace = make(sessions)
    for _ in range(3):
        async with pace.slot(HOST, FAST):
            pass
    # Three turns are given up once, and not again for each request.
    assert len(await turn_log.counts_from()) == 3 + shared.LATE_TURNS


async def test_a_refusal_that_comes_while_a_turn_is_asked_stops_that_turn(
    sessions: Sessions,
) -> None:
    """Another request of the same process met it, and it is not in the database yet."""

    async def refused_meanwhile(host: str) -> None:
        pace._closed[host] = "a bot check"

    pace = make(sessions, before_turn=refused_meanwhile)
    with pytest.raises(HostClosedError, match="a bot check"):
        async with pace.slot(HOST, POLICY):
            pytest.fail("a request after a bot check")


# --- Postgres is away -------------------------------------------------------------------- #


class Failing:
    """Fails the first `left` times it is asked for a session."""

    def __init__(self, sessions: Sessions, error: Exception, times: int) -> None:
        self.sessions, self.error, self.left = sessions, error, times

    def __call__(self) -> AsyncSession:
        if self.left > 0:
            self.left -= 1
            raise self.error
        return self.sessions()


def failing(sessions: Sessions, error: Exception, times: int) -> Any:
    return Failing(sessions, error, times)


GONE = OperationalError("SELECT 1", {}, Exception("the database system is shutting down"))


@pytest.mark.parametrize("sign", [GONE, TimeoutError()], ids=["refuses", "hangs"])
async def test_a_run_survives_a_postgres_that_is_away_for_minutes(
    sessions: Sessions, sign: Exception
) -> None:
    clock = SkippingClock()
    pace = make(failing(sessions, sign, 15), clock)
    assert await ask(pace) == 60
    assert 120 < sum(clock.sleeps) < 600
    assert max(clock.sleeps) <= 30


async def test_no_database_no_request(sessions: Sessions) -> None:
    clock = SkippingClock()
    with pytest.raises(PaceUnavailableError, match="10 minutes") as caught:
        await ask(make(failing(sessions, GONE, 10**6), clock))
    assert caught.value.host == HOST
    assert 590 <= sum(clock.sleeps) <= 640


async def test_a_mistake_in_a_query_is_not_tried_again(sessions: Sessions) -> None:
    clock = SkippingClock()
    broken = ProgrammingError("SELECT 1", {}, Exception("relation does not exist"))
    with pytest.raises(ProgrammingError):
        await ask(make(failing(sessions, broken, 1), clock))
    assert clock.sleeps == []


async def test_a_bot_check_waits_for_the_database_as_long_as_it_takes(
    sessions: Sessions, caplog: pytest.LogCaptureFixture
) -> None:
    """Without the database nobody can ask the portal. Once it is back, everybody can."""
    clock = SkippingClock()
    pace = make(sessions, clock)
    async with pace.slot(HOST, POLICY) as turn:
        pace._sessions = failing(sessions, GONE, 4000)
        await pace.answered(HOST, POLICY, turn, BOT_CHECK)
    assert sum(clock.sleeps) > 3600
    assert max(clock.sleeps) <= 1, "the others can ask again as soon as the database is back"
    assert len([r for r in caplog.records if "database is away" in r.getMessage()]) < 200
    first = next(r for r in caplog.records if r.levelname == "ERROR")
    assert "x-amzn-waf-action" in first.getMessage()  # said before the first try
    with pytest.raises(HostClosedError):
        await ask(make(sessions))


async def test_a_refusal_does_not_need_a_connection_of_the_pool(
    fresh_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After a network fault the pool is full of connections that never answer again. Each
    would cost a try of ten seconds or more."""
    monkeypatch.setattr(shared, "LAST_WORDS_SECONDS", 0.05)
    engine = create_async_engine(fresh_database_url, pool_size=1, max_overflow=0)
    pace = make(create_session_factory(engine))
    async with pace.slot(HOST, POLICY) as turn:
        pass
    async with asyncio.timeout(8), engine.connect():  # the only one
        await pace.answered(HOST, POLICY, turn, BOT_CHECK)
    assert (await row(create_session_factory(engine))).closed_reason == BOT_CHECK.reason
    await engine.dispose()


async def test_a_refusal_does_not_need_a_new_connection_either(
    sessions: Sessions, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Postgres is at its connection limit, or its name does not resolve for a moment. The
    connections that are open still work, so the others notice nothing and go on asking."""

    def nowhere(url: URL, **options: Any) -> AsyncEngine:
        return create_async_engine(url.set(host="127.0.0.1", port=1), **options)

    monkeypatch.setattr(shared, "create_async_engine", nowhere)
    monkeypatch.setattr(shared, "LAST_WORDS_SECONDS", 0.05)
    pace = make(sessions)
    async with pace.slot(HOST, POLICY) as turn:
        async with asyncio.timeout(5):
            await pace.answered(HOST, POLICY, turn, BOT_CHECK)
    assert (await row(sessions)).closed_reason == BOT_CHECK.reason


async def test_a_refusal_that_is_stored_slowly_is_stored_once(sessions: Sessions) -> None:
    """The second way starts while the first one waits for its commit."""
    pace = make(sessions)
    async with pace.slot(HOST, POLICY) as turn:
        slow_commits(sessions, shared.REFUSAL_RETRY_SECONDS + 0.5, times=1)
        await pace.answered(HOST, POLICY, turn, BOT_CHECK)
    await asyncio.sleep(0.5)
    async with sessions() as session:
        assert await session.scalar(select(func.sum(FetchSlot.refusals))) == 1
        assert await session.scalar(select(func.count()).select_from(FetchIssue)) == 1


def first_way(monkeypatch: pytest.MonkeyPatch, instead: Callable[[], Awaitable[None]]) -> None:
    """Do `instead` in place of the way over the pool. The other way works as always."""
    real: Any = SharedPace._patiently

    async def patiently(self: SharedPace, *args: Any, **options: Any) -> Any:
        if options.get("sessions") is None and not options.get("give_up", True):
            return await instead()
        return await real(self, *args, **options)

    monkeypatch.setattr(SharedPace, "_patiently", patiently)


async def test_a_stored_refusal_is_not_called_lost_while_the_other_way_ends(
    sessions: Sessions, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The worker is stopped just then, and a dead connection takes long to give up."""
    monkeypatch.setattr(shared, "LAST_WORDS_SECONDS", 0.2)

    async def dead() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(2)

    first_way(monkeypatch, dead)
    pace = make(sessions)
    async with pace.slot(HOST, POLICY) as turn:
        reporting = asyncio.create_task(pace.answered(HOST, POLICY, turn, BOT_CHECK))
        async with asyncio.timeout(20):
            while (await row(sessions)).closed_at is None:
                await asyncio.sleep(0.02)
        await asyncio.sleep(0.1)
        reporting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reporting
    assert "could not record" not in caplog.text


async def test_a_process_that_is_stopped_twice_still_says_what_it_could_not_record(
    sessions: Sessions, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The first stop gives the refusal some seconds more, and the second one ends them."""

    async def never(*args: Any, **options: Any) -> None:
        await asyncio.Event().wait()

    pace = make(sessions)
    async with pace.slot(HOST, POLICY) as turn:
        before = asyncio.all_tasks()
        monkeypatch.setattr(SharedPace, "_patiently", never)
        reporting = asyncio.create_task(pace.answered(HOST, POLICY, turn, BOT_CHECK))
        for _ in range(2):
            await asyncio.sleep(0.1)
            reporting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reporting
        await asyncio.sleep(0.1)
        assert asyncio.all_tasks() == before
    assert f"run `lawc rates close {HOST} " in caplog.text


async def test_a_mistake_in_one_way_is_in_the_log(
    sessions: Sessions, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken() -> None:
        raise ProgrammingError("SELECT 1", {}, Exception("relation does not exist"))

    async def late() -> None:
        await asyncio.sleep(shared.REFUSAL_RETRY_SECONDS + 0.1)
        await broken()

    async def slowly(session: AsyncSession, host: str) -> FetchHost:
        await asyncio.sleep(0.5)
        return await locked(session, host)

    locked = shared.locked_host
    monkeypatch.setattr(shared, "locked_host", slowly)
    first_way(monkeypatch, late)
    pace = make(sessions)
    async with pace.slot(HOST, POLICY) as turn:
        await pace.answered(HOST, POLICY, turn, BOT_CHECK)
    assert (await row(sessions)).closed_reason == BOT_CHECK.reason
    assert "relation does not exist" in caplog.text


async def test_a_mistake_in_the_first_way_does_not_keep_the_other_from_trying(
    sessions: Sessions, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pool's connections can be the fault, and it can show at once."""

    async def broken() -> None:
        raise ProgrammingError("SELECT 1", {}, Exception("relation does not exist"))

    first_way(monkeypatch, broken)
    pace = make(sessions)
    async with pace.slot(HOST, POLICY) as turn:
        await pace.answered(HOST, POLICY, turn, BOT_CHECK)
    assert (await row(sessions)).closed_reason == BOT_CHECK.reason
    assert "could not record" not in caplog.text


async def test_when_both_ways_fail_the_log_names_the_command(
    sessions: Sessions, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*args: Any, **options: Any) -> None:
        raise ProgrammingError("SELECT 1", {}, Exception("relation does not exist"))

    pace = make(sessions)
    async with pace.slot(HOST, POLICY) as turn:
        monkeypatch.setattr(SharedPace, "_patiently", broken)
        with pytest.raises(ProgrammingError):
            await pace.answered(HOST, POLICY, turn, BOT_CHECK)
    assert f"run `lawc rates close {HOST} " in caplog.text
    with pytest.raises(HostClosedError):  # this process asks no more, whatever the database says
        async with pace.slot(HOST, POLICY):
            pytest.fail("a request after a bot check")


def test_the_rest_after_an_outage_is_longer_than_a_refusal_can_need() -> None:
    """The last try before the database is back can hang for its own time, and psycopg takes
    up to as long again to cancel it. The next one comes a moment later."""
    longest = 2 * shared.DATABASE_TRY_SECONDS + shared.REFUSAL_RETRY_SECONDS
    assert longest < shared.AFTER_OUTAGE_SECONDS


async def test_every_request_of_a_process_rests_after_an_outage(sessions: Sessions) -> None:
    """One request met the outage and sleeps before its next try. Another one asks for the
    first time when the database is back: the refusal of a third may still be on its way."""
    away = failing(sessions, GONE, 1)
    clock = SkippingClock()
    pace = make(away, clock)
    policy = POLICY.model_copy(update={"max_concurrency": 2})
    async with pace.slot(HOST, policy) as turn:
        away.left = 1
        first = asyncio.create_task(pace.answered(HOST, policy, turn, answer()))
        while away.left:
            await asyncio.sleep(0)
        before = clock.ahead
        async with pace.slot(HOST, policy):
            assert clock.ahead - before >= shared.AFTER_OUTAGE_SECONDS - 1
        await first


class ServerSaysError(Exception):
    """An error that Postgres itself answered with, as psycopg passes it on."""

    def __init__(self, sqlstate: str) -> None:
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


@pytest.mark.parametrize(
    ("sqlstate", "long"),
    [
        ("55P03", False),  # a lock wait that took too long
        ("40P01", False),  # a deadlock
        ("53100", False),  # the disk is full
        ("57P01", True),  # it is being shut down
        ("57P03", True),  # it is starting
        ("08006", True),  # the connection broke
        ("53300", True),  # it takes no more connections
    ],
)
async def test_the_long_rest_follows_an_outage_only(
    sessions: Sessions, sqlstate: str, long: bool
) -> None:
    """While Postgres answers, no try hangs: the refusal of another process, tried each
    second, needs a moment and not 25 seconds."""
    clock = SkippingClock()
    error = OperationalError("SELECT 1", {}, ServerSaysError(sqlstate))
    pace = make(failing(sessions, error, 1), clock)
    await ask(pace)
    waited = sum(clock.sleeps) - 1  # the wait before the second try
    if long:
        assert waited >= shared.AFTER_OUTAGE_SECONDS - 1
    else:
        assert shared.REFUSAL_RETRY_SECONDS < waited <= 5


async def test_a_short_rest_does_not_replace_a_long_one(sessions: Sessions) -> None:
    """Postgres was away, and then answers with a lock wait before all is well."""
    clock = SkippingClock()
    away = failing(sessions, GONE, 1)
    ask_again = away.__call__

    def then_a_lock_wait() -> AsyncSession:
        if away.left == 0 and away.error is GONE:
            away.error, away.left = OperationalError("", {}, ServerSaysError("55P03")), 1
        return cast(AsyncSession, ask_again())

    pace = make(cast(Any, then_a_lock_wait), clock)
    await ask(pace)
    assert sum(clock.sleeps) >= shared.AFTER_OUTAGE_SECONDS


async def test_after_an_outage_a_refusal_is_recorded_before_anybody_asks(
    sessions: Sessions,
) -> None:
    """Another process met a bot check during the outage. It needs a moment to say so."""
    await put(sessions)
    away = failing(sessions, GONE, 3)
    since_the_last_failure = 0

    async def other_process() -> None:
        nonlocal since_the_last_failure
        since_the_last_failure += away.left == 0
        if since_the_last_failure == 2:  # the first sleep began when the database was away
            closed = {"closed_by": "run 9", "closed_reason": "a bot check"}
            await put(sessions, closed_at=datetime.now(UTC), **closed)

    clock = SkippingClock(other_process)
    with pytest.raises(HostClosedError, match="a bot check"):
        async with make(away, clock).slot(HOST, POLICY):
            pytest.fail("a request after a bot check")


async def test_a_bot_check_that_cannot_be_recorded_is_in_the_log(
    sessions: Sessions, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The process is stopped while the database is away: the log is all that is left."""
    said = "waf'; id; echo '); run `id` once the database is back"  # the portal's own text
    monkeypatch.setattr(shared, "LAST_WORDS_SECONDS", 0.05)
    pace = make(sessions)
    async with pace.slot(HOST, POLICY) as turn:
        pace._sessions = failing(sessions, GONE, 10**6)
        refusal = answer(202, outcome=FetchOutcome.BLOCKED, reason=said, bot_check=True)
        recording = asyncio.create_task(pace.answered(HOST, POLICY, turn, refusal))
        await asyncio.sleep(0.05)
        recording.cancel()
        with pytest.raises(asyncio.CancelledError):
            await recording
    last = [r for r in caplog.records if r.levelname == "ERROR"][-1]
    assert said in last.getMessage()
    # The operator copies the first command from the JSON line, as it is written there.
    command = re.search("run `([^`]*)`", JsonFormatter().format(last))
    assert command is not None
    name, *rest = shlex.split(command[1])
    args = cli._parser().parse_args(rest)
    assert (name, args.command, args.rates_command, args.host) == ("lawc", "rates", "close", HOST)
    assert (args.by, args.why) == ("WHO", "refused a request")

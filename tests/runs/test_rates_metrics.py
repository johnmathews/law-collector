"""What Prometheus and the alerts see of each portal's pace (W61)."""

import base64
import json
import logging
import re
import shlex
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from prometheus_client import REGISTRY
from pydantic import SecretStr
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from lawc import cli
from lawc.config import Settings
from lawc.db.models.fetch import (
    FetchHost,
    FetchHostEvent,
    FetchHostEventKind,
    FetchIssue,
    FetchSlot,
)
from lawc.fetch import FetchOutcome, HostPolicy
from lawc.fetch.pace import RUN_PATIENCE
from lawc.runs import rates_metrics
from lawc.runs.rates import AMSTERDAM
from lawc.runs.rates_metrics import show_pace

EU = "publications.europa.eu"
POLICY = HostPolicy(accept="*/*", crawl_delay_seconds=1.5, ceiling_per_minute=60)
POLICIES = {EU: POLICY}
Sessions = async_sessionmaker[AsyncSession]


@pytest.fixture
async def sessions(fresh_database_url: str) -> AsyncIterator[Sessions]:
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    async with engine.begin() as connection:
        await connection.execute(text("DELETE FROM fetch_host_event"))  # the known evidence
    yield async_sessionmaker(engine)
    await engine.dispose()


def series(name: str) -> dict[tuple[tuple[str, str], ...], float]:
    """The metric's series about the portal, by their other labels."""
    return {
        tuple(sorted((k, v) for k, v in sample.labels.items() if k != "portal")): sample.value
        for family in REGISTRY.collect()
        for sample in family.samples
        if sample.name == name and sample.labels.get("portal") == EU
    }


async def test_the_worker_shows_the_rate_the_rate_reached_and_the_ceiling(
    sessions: Sessions,
) -> None:
    async with sessions.begin() as session:
        session.add(FetchHost(host=EU, rate_per_minute=48, held_per_minute=48))
        at = datetime.now(UTC) - timedelta(minutes=20)
        session.add(FetchSlot(host=EU, started_at=at, rate_per_minute=48, requests=235))
    await show_pace(sessions, POLICIES)
    assert series("lawc_fetch_host_rate") == {(): 48}
    assert series("lawc_fetch_host_reached") == {(): 47}
    assert series("lawc_fetch_host_ceiling") == {(): 60}


async def test_the_rate_reached_covers_a_day_and_only_the_slots_with_requests(
    sessions: Sessions,
) -> None:
    """A portal that is asked once a day still shows how fast that went."""
    async with sessions.begin() as session:
        session.add(FetchHost(host=EU, rate_per_minute=48, held_per_minute=48))
        for hours, requests in ((23, 200), (22, 100), (25, 5)):
            at = datetime.now(UTC) - timedelta(hours=hours)
            session.add(FetchSlot(host=EU, started_at=at, rate_per_minute=48, requests=requests))
    await show_pace(sessions, POLICIES)
    assert series("lawc_fetch_host_reached") == {(): 30}


async def test_at_half_speed_the_rate_set_is_still_shown_in_full(sessions: Sessions) -> None:
    """The state says that the portal is asked at half of it."""
    async with sessions.begin() as session:
        slow = datetime.now(UTC) + timedelta(minutes=30)
        session.add(FetchHost(host=EU, rate_per_minute=48, held_per_minute=48, slow_until=slow))
    await show_pace(sessions, POLICIES)
    assert series("lawc_fetch_host_rate") == {(): 48}


async def test_each_problem_counts_once_per_day_in_amsterdam_over_seven_days(
    sessions: Sessions,
) -> None:
    today = datetime.now(AMSTERDAM).replace(hour=0, minute=0, second=0, microsecond=0)
    days = [today - timedelta(days=ago) for ago in range(7)]  # each its own midnight
    late = timedelta(minutes=5)
    problems = [
        (today, 503, FetchOutcome.ERROR),
        (today, 503, FetchOutcome.THROTTLED),  # it asked for a pause, and is one problem
        (days[1], 429, FetchOutcome.THROTTLED),
        (days[1], 403, FetchOutcome.BLOCKED),
        (days[1], 503, FetchOutcome.BLOCKED),  # a bot check can have any status
        (today - late, 500, FetchOutcome.ERROR),  # still yesterday
        (days[6], None, FetchOutcome.ERROR),
        (days[6], 406, FetchOutcome.ERROR),
        (days[6] - late, None, FetchOutcome.ERROR),  # an eighth day
    ]
    async with sessions.begin() as session:
        for at, status, outcome in problems:
            session.add(
                FetchIssue(
                    host=EU,
                    at=at,
                    url="https://portal.example/a",
                    status=status,
                    outcome=outcome,
                    rate_per_minute=48,
                    detail="why",
                )
            )
    rates_metrics.HOST_PROBLEMS.labels(EU, "refused", "2020-01-01").set(3)  # left by an older day
    await show_pace(sessions, POLICIES)
    found = {
        (dict(labels)["day"], dict(labels)["kind"]): value
        for labels, value in series("lawc_fetch_host_problems").items()
    }
    kinds = ("server_error", "no_answer", "told_to_wait", "refused", "other")
    names = [f"{day:%Y-%m-%d}" for day in days]
    assert set(found) == {(day, kind) for day in names for kind in kinds}
    assert {at: count for at, count in found.items() if count} == {
        (names[0], "server_error"): 2,
        (names[1], "server_error"): 1,
        (names[1], "told_to_wait"): 1,
        (names[1], "refused"): 2,
        (names[6], "no_answer"): 1,
        (names[6], "other"): 1,
    }


HOUR = timedelta(hours=1)


@pytest.mark.parametrize(
    ("row", "state"),
    [
        ({}, "normal"),
        ({"rate_per_minute": 48, "trial_since": -HOUR}, "trial"),
        ({"trial_since": -HOUR, "slow_until": HOUR}, r"half speed until TIME"),
        ({"slow_until": HOUR, "slow_percent": 80}, r"80% speed until TIME"),
        ({"slow_until": HOUR, "slow_percent": 50}, r"half speed until TIME"),
        ({"slow_until": -HOUR, "paused_until": -HOUR}, "normal"),
        ({"slow_until": HOUR, "paused_until": 2 * HOUR}, r"paused until TIME"),
        ({"closed_at": -HOUR, "paused_until": HOUR}, "closed"),
    ],
)
async def test_the_state_is_what_stops_the_portal_most(
    sessions: Sessions, row: dict[str, Any], state: str
) -> None:
    now = datetime.now(UTC)
    columns = {k: now + v if isinstance(v, timedelta) else v for k, v in row.items()}
    if "closed_at" in row:
        columns |= {"closed_by": "john", "closed_reason": "a bot check"}
    async with sessions.begin() as session:
        session.add(FetchHost(host=EU, **columns))
    await show_pace(sessions, POLICIES)
    [(labels, value)] = series("lawc_fetch_host_state").items()
    assert value == 1
    assert re.fullmatch(state.replace("TIME", STATE_TIME), dict(labels)["state"])


STATE_TIME = r"\d+ \w{3} \d\d:\d\d CES?T"


async def test_a_portal_without_a_record_shows_its_start_rate_and_nothing_reached(
    sessions: Sessions,
) -> None:
    await show_pace(sessions, POLICIES)
    assert series("lawc_fetch_host_rate") == {(): 40}
    assert series("lawc_fetch_host_reached") == {(): 0}
    assert series("lawc_fetch_host_pause_seconds") == {}
    assert series("lawc_fetch_trial_result") == {}


async def test_a_pause_shows_what_is_left_of_it_and_when_it_ends(sessions: Sessions) -> None:
    until = datetime.now(UTC) + timedelta(hours=50)
    async with sessions.begin() as session:
        session.add(FetchHost(host=EU, paused_until=until, pause_reason="HTTP 503"))
    await show_pace(sessions, POLICIES)
    [(labels, left)] = series("lawc_fetch_host_pause_seconds").items()
    assert left == pytest.approx(50 * 3600, abs=60)
    assert re.fullmatch(r"\d+ \w{3} \d\d:\d\d CES?T", dict(labels)["until"])

    async with sessions.begin() as session:  # the portal asks for longer: one series, the new end
        await session.execute(update(FetchHost).values(paused_until=until + timedelta(hours=5)))
    await show_pace(sessions, POLICIES)
    [(longer, _)] = series("lawc_fetch_host_pause_seconds").items()
    assert longer != labels

    async with sessions.begin() as session:
        await session.execute(update(FetchHost).values(paused_until=None, pause_reason=None))
    await show_pace(sessions, POLICIES)
    assert series("lawc_fetch_host_pause_seconds") == {}


def test_the_alert_for_a_long_pause_starts_where_a_run_stops_waiting() -> None:
    assert RUN_PATIENCE.longest == rates_metrics.LONG_PAUSE_SECONDS


async def tried(sessions: Sessions, result: FetchHostEventKind, why: str, ago: timedelta) -> None:
    """A trial at 48, after a time at 40, that finished `ago`."""
    end = datetime.now(UTC) - ago
    start = end - timedelta(hours=30)
    held = result is FetchHostEventKind.TRIAL_HELD
    async with sessions.begin() as session:
        rate = 48 if held else 40
        session.add(FetchHost(host=EU, rate_per_minute=rate, held_per_minute=rate))
        for at, at_rate, times in (
            (start - timedelta(days=2), 40, {"0.25": 60, "1": 40}),
            (start - timedelta(days=40), 40, {"60": 900}),
            (start + timedelta(hours=1), 48, {"0.5": 60, "5": 40}),
            (start + timedelta(hours=2), 40, {"60": 900}),
        ):
            session.add(
                FetchSlot(
                    host=EU, started_at=at, rate_per_minute=at_rate, requests=100, first_byte=times
                )
            )
        session.add(
            FetchHostEvent(
                host=EU, at=start, kind="set", old_rate=40, new_rate=48, who="john", why="step"
            )
        )
        await session.flush()
        old, new = (40, 48) if held else (48, 40)
        session.add(
            FetchHostEvent(
                host=EU, at=end, kind=result, old_rate=old, new_rate=new, who="run 60", why=why
            )
        )


def said() -> str:
    [(labels, value)] = series("lawc_fetch_trial_result").items()
    assert value == 1
    return dict(labels)["said"]


TIMES = "half within 0.25 s before and 0.5 s during, 95% within 1 s before and 5 s during"


async def test_a_trial_that_held_gives_the_times_and_the_command_for_the_next_step(
    sessions: Sessions,
) -> None:
    await tried(sessions, FetchHostEventKind.TRIAL_HELD, "24 hours", timedelta(minutes=10))
    await show_pace(sessions, POLICIES)
    message = said()
    assert "the trial at 48 a minute held" in message
    assert TIMES in message
    [command] = re.findall(r"`(lawc [^`]+)`", message)
    args = cli._parser().parse_args(shlex.split(command)[1:])
    assert (args.rates_command, args.host, args.rate) == ("set", EU, 60)


@pytest.mark.parametrize("result", [FetchHostEventKind.TRIAL_HELD, FetchHostEventKind.TRIAL_ENDED])
async def test_the_message_waits_until_the_last_slot_of_the_trial_is_full(
    sessions: Sessions, result: FetchHostEventKind
) -> None:
    """It is a label: another text would be a second message. A late answer still counts in
    the slot in which the trial finished, up to five minutes later."""
    await tried(sessions, result, "HTTP 429", timedelta(minutes=5, seconds=30))
    await show_pace(sessions, POLICIES)
    assert series("lawc_fetch_trial_result") == {}
    async with sessions.begin() as session:
        end = await session.scalar(select(func.max(FetchHostEvent.at)))
        assert end is not None
        session.add(
            FetchSlot(
                host=EU,
                started_at=end - timedelta(seconds=1),
                rate_per_minute=48,
                requests=900,
                first_byte={"60": 900},
            )
        )
        await session.execute(
            update(FetchHostEvent).values(at=FetchHostEvent.at - timedelta(seconds=40))
        )
        await session.execute(
            update(FetchSlot)
            .where(FetchSlot.first_byte.has_key("60"), FetchSlot.rate_per_minute == 48)
            .values(started_at=FetchSlot.started_at - timedelta(seconds=40))
        )
    await show_pace(sessions, POLICIES)
    assert "95% within 1 s before and 60 s during" in said()


@pytest.mark.parametrize("result", [FetchHostEventKind.TRIAL_HELD, FetchHostEventKind.TRIAL_ENDED])
async def test_a_closed_portal_gets_no_message_about_its_trial(
    sessions: Sessions, result: FetchHostEventKind
) -> None:
    """The alert "portal closed" speaks. "The rate is back to 40" or a next step would be wrong."""
    await tried(sessions, result, "a bot check", timedelta(minutes=20))
    async with sessions.begin() as session:
        await session.execute(
            update(FetchHost).values(
                closed_at=func.now(), closed_by="run 60", closed_reason="a bot check"
            )
        )
    await show_pace(sessions, POLICIES)
    assert series("lawc_fetch_trial_result") == {}


async def test_a_short_trial_is_compared_by_the_slot_in_which_it_ended(sessions: Sessions) -> None:
    await tried(sessions, FetchHostEventKind.TRIAL_ENDED, "HTTP 429", timedelta(minutes=10))
    async with sessions.begin() as session:
        end = await session.scalar(select(func.max(FetchHostEvent.at)))
        assert end is not None
        await session.execute(
            update(FetchSlot)
            .where(FetchSlot.rate_per_minute == 48)
            .values(started_at=end - timedelta(minutes=2))
        )
    await show_pace(sessions, POLICIES)
    assert TIMES in said()


async def test_before_is_the_rate_in_use_before_the_trial_not_the_last_that_held(
    sessions: Sessions,
) -> None:
    """Held 60, lowered to 40 for weeks, then 48 is tried."""
    await tried(sessions, FetchHostEventKind.TRIAL_ENDED, "HTTP 429", timedelta(minutes=10))
    async with sessions.begin() as session:
        await session.execute(
            update(FetchHostEvent)
            .where(FetchHostEvent.kind == FetchHostEventKind.TRIAL_ENDED)
            .values(new_rate=60)
        )
    await show_pace(sessions, POLICIES)
    message = said()
    assert "back to 60" in message
    assert TIMES in message


async def test_without_answers_from_before_the_trial_the_message_says_so(
    sessions: Sessions,
) -> None:
    """Backfills from before the record left none, so this is what a first trial can meet."""
    await tried(sessions, FetchHostEventKind.TRIAL_HELD, "24 hours", timedelta(minutes=10))
    async with sessions.begin() as session:
        await session.execute(delete(FetchSlot).where(FetchSlot.rate_per_minute == 40))
    await show_pace(sessions, POLICIES)
    message = said()
    assert "half within 0.5 s and 95% within 5 s during the trial" in message
    assert "none recorded at 40 before it" in message
    assert " - " not in message


async def test_a_trial_that_held_at_the_ceiling_names_no_next_step(sessions: Sessions) -> None:
    await tried(sessions, FetchHostEventKind.TRIAL_HELD, "24 hours", timedelta(minutes=10))
    await show_pace(sessions, {EU: POLICY.model_copy(update={"ceiling_per_minute": 48})})
    message = said()
    assert "its ceiling" in message
    assert "lawc rates set" not in message


async def test_a_trial_that_ended_gives_the_cause_last(sessions: Sessions) -> None:
    cause = "HTTP 429 `lawc rates open x`" + "y" * 2000
    await tried(sessions, FetchHostEventKind.TRIAL_ENDED, cause, timedelta(minutes=10))
    await show_pace(sessions, POLICIES)
    message = said()
    assert "the trial at 48 a minute ended" in message
    assert "back to 40" in message
    assert TIMES in message
    assert message.index(f"`lawc rates show {EU}`") < message.index("HTTP 429")
    assert len(EU) + len(message) < 900, "Pushover cuts a message at 1,024 characters"


async def test_the_result_of_a_trial_is_shown_for_three_hours_or_until_the_next_step(
    sessions: Sessions,
) -> None:
    await tried(sessions, FetchHostEventKind.TRIAL_HELD, "24 hours", timedelta(minutes=170))
    await show_pace(sessions, POLICIES)
    assert said()
    async with sessions.begin() as session:
        earlier = FetchHostEvent.at - timedelta(minutes=20)
        await session.execute(update(FetchHostEvent).values(at=earlier))
    await show_pace(sessions, POLICIES)
    assert series("lawc_fetch_trial_result") == {}

    async with sessions.begin() as session:
        later = FetchHostEvent.at + timedelta(minutes=60)
        await session.execute(update(FetchHostEvent).values(at=later))
    await show_pace(sessions, POLICIES)
    assert said()
    async with sessions.begin() as session:
        session.add(
            FetchHostEvent(
                host=EU, kind="set", old_rate=48, new_rate=60, who="john", why="next step"
            )
        )
    await show_pace(sessions, POLICIES)
    assert series("lawc_fetch_trial_result") == {}


# --- when a key ends ------------------------------------------------------------------------ #

KEYED = {EU: HostPolicy(accept="*/*", bearer_setting="uk_fca_handbook_api_key")}
VARIABLE = "LAWC_UK_FCA_HANDBOOK_API_KEY"


def _token(claims: dict[str, Any]) -> str:
    return f"x.{base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=')}.x"


@pytest.fixture
def key_ends() -> Iterator[Callable[[str], None]]:
    """Read a key as the worker does when it starts."""

    def show(key: str) -> None:
        settings = Settings(_env_file=None, uk_fca_handbook_api_key=SecretStr(key))
        rates_metrics.show_key_ends(KEYED | {"www.example.test": POLICY}, settings)

    yield show
    rates_metrics.KEY_END.clear()


def test_the_worker_shows_when_a_portals_key_ends(key_ends: Callable[[str], None]) -> None:
    ends = datetime(2027, 4, 1, 12, 13, tzinfo=UTC)
    key_ends(_token({"exp": int(ends.timestamp())}))
    labels = (("ends", "1 Apr 2027 14:13 CEST"), ("setting", VARIABLE))
    assert series("lawc_fetch_key_end_timestamp_seconds") == {labels: ends.timestamp()}


@pytest.mark.parametrize(
    ("key", "said"),
    [
        ("", f"its key is missing. Set {VARIABLE}"),
        ("MADE UP KEY", f"the text in {VARIABLE} is no key"),
        ("MADE-UP-KEY-0123", f"the key in {VARIABLE} does not say when it ends"),
        (_token({"exp": 253402300799}), "does not say when it ends"),
    ],
)
def test_a_key_without_an_end_is_a_line_in_the_log_and_stops_no_worker(
    key_ends: Callable[[str], None], caplog: pytest.LogCaptureFixture, key: str, said: str
) -> None:
    caplog.set_level(logging.INFO)
    key_ends(key)
    assert series("lawc_fetch_key_end_timestamp_seconds") == {}
    [record] = caplog.records
    assert said in record.getMessage()
    assert "MADE" not in caplog.text

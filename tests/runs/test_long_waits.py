"""W49: a run whose source answers "unavailable, come back in 30 minutes".

On 2026-12-26 one such answer (503 with `Retry-After: 1800`) to a page of discovery ended
an EU backfill after 3.5 hours. The run waits now, within a budget. These tests run on a
private Postgres database with the toy source; the clock is a manual one that looks at the
database whenever the run starts a long wait. A real 30 minutes of silence was measured by
hand (journal, 2026-12-26).
"""

import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import date, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from sqlalchemy import select, text

from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Run, RunKind, RunStatus, RunVerdict
from lawc.fetch import ManualClock
from lawc.fetch.shared import SharedPace
from lawc.pipeline.service import run_pipeline
from lawc.runs import service
from lawc.runs.jobs import find_dead_publishes, prune_staged_items
from lawc.runs.locking import SourceBusyError
from lawc.runs.service import RunEnvironment, run_source

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi

WINDOW = (date(2026, 1, 1), date(2026, 1, 1))
HALF_AN_HOUR = 1800


class WatchedClock(ManualClock):
    """A manual clock that calls `look` at the start of every long wait."""

    def __init__(self, look: Callable[[], Awaitable[None]] | None = None) -> None:
        super().__init__()
        self.look = look

    async def sleep(self, seconds: float) -> None:
        if seconds > 60 and self.look is not None:
            await self.look()
        await super().sleep(seconds)

    @property
    def long_waits(self) -> list[float]:
        return [seconds for seconds in self.sleeps if seconds > 60]


def _unavailable(api: "ToyApi", refuse: Callable[[httpx2.Request], bool]) -> httpx2.MockTransport:
    """The toy API, answering 503 with `Retry-After: 1800` to the requests `refuse` picks."""

    async def handle(request: httpx2.Request) -> httpx2.Response:
        if refuse(request):
            return httpx2.Response(503, headers={"retry-after": str(HALF_AN_HOUR)})
        return await api.handle(request)

    return httpx2.MockTransport(handle)


async def _backfill(env: RunEnvironment, source: RegisteredSource) -> Any:
    return await run_pipeline(env, source, kind=RunKind.BACKFILL, window=WINDOW, route="all")


async def test_a_page_of_discovery_answered_503_is_waited_out_and_the_run_is_published(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    for name in ("A", "B"):
        toy_api.add(name)
    answers = iter([True])
    clock = WatchedClock()
    env = replace(
        run_env,
        clock=clock,
        transport=_unavailable(toy_api, lambda r: r.url.path == "/all" and next(answers, False)),
    )

    outcome = await _backfill(env, toy)

    assert clock.long_waits == [HALF_AN_HOUR]
    assert (outcome.run.status, outcome.run.parsed) == (RunStatus.SUCCEEDED, 2)
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason


async def test_a_run_waits_as_long_at_the_pace_that_production_uses(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The other tests here give the run a clock, and so a pace in memory. This one keeps the
    shared pace in Postgres, and only skips its waits."""
    toy_api.add("A")
    clock = ManualClock()
    skipping = partial(SharedPace, clock=clock, ahead=lambda: sum(clock.sleeps))
    monkeypatch.setattr(service, "SharedPace", skipping)
    answers = iter([True])
    transport = _unavailable(toy_api, lambda r: r.url.path == "/all" and next(answers, False))

    started = time.monotonic()
    outcome = await _backfill(replace(run_env, transport=transport), toy)
    for_real = time.monotonic() - started  # it looks at the row 360 times meanwhile

    assert (outcome.run.status, outcome.run.parsed) == (RunStatus.SUCCEEDED, 1)
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE
    assert sum(clock.sleeps) + for_real >= HALF_AN_HOUR - 1


async def test_a_source_down_for_every_document_stops_the_run_when_its_waits_are_used_up(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    for n in range(12):
        toy_api.add(f"D{n}")
    clock = WatchedClock()
    env = replace(
        run_env,
        clock=clock,
        transport=_unavailable(toy_api, lambda r: r.url.path.startswith("/docs/")),
    )

    outcome = await _backfill(env, toy)

    # Without the total: 12 documents, two waits each, 12 hours.
    assert sum(clock.long_waits) == 10800
    # It stops there, instead of failing the documents it never asked for one by one.
    assert outcome.run.status == RunStatus.FAILED
    assert "0s left of 10800s for long waits" in (outcome.run.error or "")
    assert (outcome.run.discovered, outcome.run.failed) == (4, 3)
    assert outcome.publish.verdict is RunVerdict.QUARANTINED
    # A portal that is down is no fault of the collector: triage reads this as passing.
    async with run_env.session_factory() as session:
        stats = (await session.scalars(select(Run.stats))).one()
    assert stats["fetch_outcomes"] == {"ok": 1, "error": 2, "throttled": 2}
    assert (stats["stopped"], stats["stopped_host"]) == ("pause", "toy.example.test")
    assert "closed_host" not in stats


async def test_while_a_run_waits_its_lock_holds_and_housekeeping_leaves_it_alone(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """The wait comes after the first document is staged, so there is something to lose."""
    for name in ("A", "B"):
        toy_api.add(name)
    seen: dict[str, Any] = {}

    async def look() -> None:
        with pytest.raises(SourceBusyError):
            await run_source(run_env, toy, kind=RunKind.BACKFILL, window=WINDOW, route="all")
        seen["dead publishes"] = await find_dead_publishes(
            run_env.session_factory, stalled_after=300, retention=timedelta(days=3)
        )
        seen["pruned"] = await prune_staged_items(
            run_env.session_factory, older_than=timedelta(seconds=0)
        )
        async with run_env.session_factory() as session:
            seen["staged"] = await session.scalar(text("select count(*) from staged_item"))
            seen["runs"] = [row.status for row in await session.scalars(_all_runs())]
            # A transaction left open for half an hour would hold back vacuum, and die
            # under an idle-in-transaction limit.
            seen["open transactions"] = await session.scalar(
                text(
                    "select count(*) from pg_stat_activity where datname = current_database() "
                    "and pid <> pg_backend_pid() and state like 'idle in transaction%'"
                )
            )

    answers = iter([True])
    clock = WatchedClock(look)
    env = replace(
        run_env,
        clock=clock,
        transport=_unavailable(
            toy_api, lambda r: r.url.path == "/docs/B.json" and next(answers, False)
        ),
    )

    outcome = await _backfill(env, toy)

    assert clock.long_waits == [HALF_AN_HOUR]
    assert seen["staged"] == 1
    assert seen["runs"] == [RunStatus.RUNNING]
    assert seen["dead publishes"] == []
    assert seen["open transactions"] == 0
    assert outcome.run.parsed == 2
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason


def _all_runs() -> Any:
    return select(Run)

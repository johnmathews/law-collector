"""W49: a run whose source answers "unavailable, come back in 30 minutes".

On 2026-12-26 one such answer (503 with `Retry-After: 1800`) to a page of discovery ended
an EU backfill after 3.5 hours. The run waits now, within a budget. These tests run on a
private Postgres database with the toy source; the clock is a manual one that looks at the
database whenever the run starts a long wait. A real 30 minutes of silence was measured by
hand (journal, 2026-12-26).
"""

from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from sqlalchemy import text

from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Run, RunKind, RunStatus, RunVerdict
from lawc.fetch import HostPolicy, ManualClock, RetryPolicy
from lawc.pipeline.service import run_pipeline
from lawc.runs.jobs import find_dead_publishes, prune_staged_items
from lawc.runs.locking import SourceBusyError
from lawc.runs.service import RunEnvironment, run_source

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi

WINDOW = (date(2026, 1, 1), date(2026, 1, 1))
HALF_AN_HOUR = 1800


@pytest.fixture
def patient(toy: RegisteredSource) -> RegisteredSource:
    """The toy source, waiting as eu_cellar does: an hour at most, three hours a run."""
    retry = RetryPolicy(max_long_wait_seconds=3600, long_wait_budget_seconds=10800)
    hosts: dict[str, HostPolicy] = {
        host: policy.model_copy(update={"retry": retry})
        for host, policy in toy.config.hosts.items()
    }
    return replace(toy, config=toy.config.model_copy(update={"hosts": hosts}))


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
    run_env: RunEnvironment, patient: RegisteredSource, toy_api: "ToyApi"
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

    outcome = await _backfill(env, patient)

    assert clock.long_waits == [HALF_AN_HOUR]
    assert (outcome.run.status, outcome.run.parsed) == (RunStatus.SUCCEEDED, 2)
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason


async def test_a_source_down_for_every_document_cannot_hold_a_run_past_its_budget(
    run_env: RunEnvironment, patient: RegisteredSource, toy_api: "ToyApi"
) -> None:
    for n in range(12):
        toy_api.add(f"D{n}")
    clock = WatchedClock()
    env = replace(
        run_env,
        clock=clock,
        transport=_unavailable(toy_api, lambda r: r.url.path.startswith("/docs/")),
    )

    outcome = await _backfill(env, patient)

    # Without the budget: 12 documents, two waits each, 12 hours.
    assert sum(clock.long_waits) == 10800
    assert (outcome.run.discovered, outcome.run.failed) == (12, 12)
    assert outcome.publish.verdict is not RunVerdict.PUBLISHABLE


async def test_while_a_run_waits_its_lock_holds_and_housekeeping_leaves_it_alone(
    run_env: RunEnvironment, patient: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """The wait comes after the first document is staged, so there is something to lose."""
    for name in ("A", "B"):
        toy_api.add(name)
    seen: dict[str, Any] = {}

    async def look() -> None:
        with pytest.raises(SourceBusyError):
            await run_source(run_env, patient, kind=RunKind.BACKFILL, window=WINDOW, route="all")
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

    outcome = await _backfill(env, patient)

    assert clock.long_waits == [HALF_AN_HOUR]
    assert seen["staged"] == 1
    assert seen["runs"] == [RunStatus.RUNNING]
    assert seen["dead publishes"] == []
    assert seen["open transactions"] == 0
    assert outcome.run.parsed == 2
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason


def _all_runs() -> Any:
    from sqlalchemy import select

    return select(Run)

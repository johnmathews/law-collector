"""Two concurrent runs of one source cannot both proceed (W5 acceptance), on real Postgres.

`run_source` holds a Postgres advisory lock per source for the whole run, on a
connection of its own. A second run of the same source, from this process or any other,
fails at once with SourceBusyError and writes no run row. The lock dies with its
connection, so a crashed worker never leaves a source locked.
"""

import asyncio
import shutil
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import httpx2
import pytest
from prometheus_client import CollectorRegistry
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from lawc.collectors.registry import RegisteredSource, load_source_package
from lawc.db.models import Run, RunKind, RunStatus
from lawc.db.models.fetch import FetchHost
from lawc.db.session import create_session_factory
from lawc.fetch.errors import CallerReplacedError
from lawc.health import Action, HealthEvaluator, TriageDecision
from lawc.health.metrics import HealthMetrics
from lawc.pipeline import service as pipeline_service
from lawc.pipeline.publish import publish_run
from lawc.pipeline.service import run_pipeline
from lawc.runs.cancel import RunCancelledError, cancel_run
from lawc.runs.locking import SourceBusyError, source_lock
from lawc.runs.service import (
    CollectingSink,
    RunEnvironment,
    _still_ours,
    holding_source,
    run_source,
)

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi


async def _runs(env: RunEnvironment) -> list[Run]:
    async with env.session_factory() as session:
        return list((await session.scalars(select(Run).order_by(Run.id))).all())


async def test_a_second_run_of_a_running_source_is_refused(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    toy_api.feed_gate = asyncio.Event()
    first = asyncio.create_task(run_source(run_env, toy, kind=RunKind.SCHEDULED))
    # The first run is inside discovery, holding the lock.
    await asyncio.wait_for(toy_api.feed_entered.wait(), timeout=10)

    with pytest.raises(SourceBusyError, match="toy_source"):
        await run_source(run_env, toy, kind=RunKind.MANUAL)

    toy_api.feed_gate.set()
    outcome = await asyncio.wait_for(first, timeout=10)
    assert outcome.status == "succeeded"
    runs = await _runs(run_env)
    assert [(run.kind, run.status) for run in runs] == [("scheduled", "succeeded")]
    assert len([r for r in toy_api.requests if r.url.path == "/changes"]) == 1


async def test_of_two_runs_started_together_exactly_one_proceeds(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    toy_api.feed_gate = asyncio.Event()
    tasks = [
        asyncio.create_task(run_source(run_env, toy, kind=RunKind.SCHEDULED)) for _ in range(2)
    ]
    await asyncio.wait_for(toy_api.feed_entered.wait(), timeout=10)
    # The winner is inside. It may finish once the other has been refused: a run that is slow
    # to connect would otherwise take the lock after it, and both would succeed.
    await asyncio.wait(tasks, timeout=10, return_when=asyncio.FIRST_COMPLETED)
    toy_api.feed_gate.set()
    results = await asyncio.gather(*tasks, return_exceptions=True)

    busy = [r for r in results if isinstance(r, SourceBusyError)]
    done = [r for r in results if not isinstance(r, BaseException)]
    assert (len(busy), len(done)) == (1, 1)
    assert len(await _runs(run_env)) == 1


async def test_the_lock_is_released_after_a_run(
    run_env: RunEnvironment, toy: RegisteredSource
) -> None:
    first = await run_source(run_env, toy, kind=RunKind.MANUAL)
    second = await run_source(run_env, toy, kind=RunKind.MANUAL)
    assert (first.status, second.status) == ("succeeded", "succeeded")


async def test_the_lock_dies_with_its_connection(
    run_env: RunEnvironment, toy: RegisteredSource, fresh_database_url: str
) -> None:
    # A worker that crashes mid-run loses its connection, and with it the lock.
    await run_source(run_env, toy, kind=RunKind.MANUAL)  # creates the source row
    async with run_env.session_factory() as session:
        source_id = await session.scalar(text("SELECT id FROM source WHERE key = 'toy_source'"))
    assert isinstance(source_id, int)

    crashed = create_async_engine(fresh_database_url, poolclass=NullPool)
    try:
        holder = source_lock(crashed, source_id, "toy_source")
        await holder.__aenter__()
        with pytest.raises(SourceBusyError):
            await run_source(run_env, toy, kind=RunKind.MANUAL)
        async with run_env.engine.connect() as conn:
            await conn.execute(
                # Only this test's database: every test database numbers its first
                # source 1, so an unscoped query kills other tests' runs (other xdist
                # workers, other checkouts) that hold the same lock key.
                text(
                    "SELECT pg_terminate_backend(pid) FROM pg_locks "
                    "WHERE locktype = 'advisory' AND objid = :id AND database = "
                    "(SELECT oid FROM pg_database WHERE datname = current_database())"
                ),
                {"id": source_id},
            )
        outcome = await run_source(run_env, toy, kind=RunKind.MANUAL)
        assert outcome.status == "succeeded"
    finally:
        await crashed.dispose()


async def test_different_sources_run_side_by_side(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", tmp_path: Path
) -> None:
    other_dir = tmp_path / "toy_other"
    shutil.copytree(toy.path, other_dir, ignore=shutil.ignore_patterns("__pycache__"))
    toml = other_dir / "source.toml"
    toml.write_text(
        toml.read_text(encoding="utf-8").replace('key = "toy_source"', 'key = "toy_other"'),
        encoding="utf-8",
    )
    other = load_source_package(other_dir)
    toy_api.feed_gate = asyncio.Event()

    first = asyncio.create_task(run_source(run_env, toy, kind=RunKind.SCHEDULED))
    second = asyncio.create_task(run_source(run_env, other, kind=RunKind.SCHEDULED))
    await asyncio.sleep(0.2)
    toy_api.feed_gate.set()
    outcomes = await asyncio.wait_for(asyncio.gather(first, second), timeout=10)
    assert [o.status for o in outcomes] == ["succeeded", "succeeded"]


# --- a run that outlives its lock's connection (W61) ------------------------------------ #

# A run waits up to ten minutes for a Postgres that is away (`lawc.fetch.shared`), and then
# goes on. Its lock was on a connection that died, so it must take the lock again.

LOCK_HOLDERS = (
    "FROM pg_locks WHERE locktype = 'advisory' AND database = "
    "(SELECT oid FROM pg_database WHERE datname = current_database())"
)


@pytest.fixture
async def other(fresh_database_url: str) -> AsyncIterator[AsyncEngine]:
    """Another process's connections."""
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    yield engine
    await engine.dispose()


async def lose_the_lock(engine: AsyncEngine) -> None:
    """End the lock's connection, as a restart of Postgres does."""
    async with engine.connect() as connection:
        await connection.execute(text(f"SELECT pg_terminate_backend(pid) {LOCK_HOLDERS}"))
        while await connection.scalar(text(f"SELECT count(*) {LOCK_HOLDERS}")):
            await asyncio.sleep(0.01)


def at(
    env: RunEnvironment, toy_api: "ToyApi", steps: dict[str, Callable[[], Awaitable[None]]]
) -> RunEnvironment:
    """The environment with a portal that does a step before it answers for a document."""

    async def handle(request: httpx2.Request) -> httpx2.Response:
        if step := steps.get(request.url.path.removeprefix("/docs/").removesuffix(".json")):
            await step()
        return await toy_api.handle(request)

    return replace(env, transport=httpx2.MockTransport(handle))


def asked(toy_api: "ToyApi") -> list[str]:
    return [request.url.path for request in toy_api.requests]


async def test_a_run_takes_its_lock_again_after_its_connection_was_lost(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", other: AsyncEngine
) -> None:
    toy_api.add("A")
    toy_api.add("B")
    refused: list[str] = []

    async def start_another() -> None:
        try:
            async with source_lock(other, 1, "toy_source"):
                pass
        except SourceBusyError as error:
            refused.append(str(error))

    env = at(run_env, toy_api, {"A": lambda: lose_the_lock(other), "B": start_another})
    outcome = await run_source(env, toy, kind=RunKind.MANUAL)
    assert outcome.status == "succeeded"
    assert outcome.parsed == 2
    assert len(refused) == 1, "a second run could start beside the first"
    async with source_lock(other, 1, "toy_source"):
        pass  # and the run let go of the new lock at its end


async def test_a_run_stops_when_another_run_took_its_lock(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", other: AsyncEngine
) -> None:
    toy_api.add("A")
    toy_api.add("B")
    second = source_lock(other, 1, "toy_source")

    async def take_over() -> None:
        await lose_the_lock(other)
        await second.__aenter__()

    env = at(run_env, toy_api, {"A": take_over})
    try:
        sink = CollectingSink()
        outcome = await run_source(env, toy, kind=RunKind.MANUAL, sink=sink)
        assert outcome.status == "failed"
        assert "lost its run lock" in (outcome.error or "")
        assert asked(toy_api) == ["/changes", "/docs/A.json"]
        assert sink.documents == [], "A was on its way when the lock was lost"
        with pytest.raises(SourceBusyError):  # the other run's lock is untouched
            async with source_lock(run_env.engine, 1, "toy_source"):
                pass
    finally:
        await second.__aexit__(None, None, None)


async def test_a_run_that_lost_its_lock_opens_no_incident(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", other: AsyncEngine
) -> None:
    """Also after an ordinary 404. An incident could start a paid repair session."""
    toy_api.add("A")
    toy_api.add("B")
    toy_api.statuses["A"] = 404
    second = source_lock(other, 1, "toy_source")

    async def take_over() -> None:
        await lose_the_lock(other)
        await second.__aenter__()

    decisions: list[TriageDecision] = []

    async def triaged(decision: TriageDecision) -> None:
        decisions.append(decision)

    health = HealthEvaluator(metrics=HealthMetrics(CollectorRegistry()), on_triage=triaged)
    env = at(run_env, toy_api, {"A": take_over})
    try:
        outcome = await run_pipeline(env, toy, kind=RunKind.SCHEDULED, verdicts=health)
    finally:
        await second.__aexit__(None, None, None)
    assert "lost its run lock" in (outcome.run.error or "")
    stats = (await _runs(run_env))[0].stats
    assert (stats["stopped"], stats["fetch_outcomes"]) == ("lock", {"ok": 1, "not_found": 1})
    assert [decision.actions for decision in decisions] == [(Action.QUARANTINE, Action.RETRY)]
    assert decisions[0].failing_host is None


async def test_a_run_stops_when_another_run_came_and_went(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", other: AsyncEngine
) -> None:
    """The other run closed this one as abandoned, and may have published newer documents."""
    toy_api.add("A")
    toy_api.add("B")

    async def another_run() -> None:
        await lose_the_lock(other)
        async with other.begin() as connection:
            await connection.execute(text("UPDATE run SET status = 'failed', finished_at = now()"))

    env = at(run_env, toy_api, {"A": another_run})
    outcome = await run_source(env, toy, kind=RunKind.MANUAL)
    assert outcome.status == "failed"
    assert "lost its run lock" in (outcome.error or "")
    assert asked(toy_api) == ["/changes", "/docs/A.json"]


async def test_a_run_that_a_person_cancelled_during_an_outage_stays_cancelled(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", other: AsyncEngine
) -> None:
    """The lock went with its connection, so `lawc runs cancel` finds it free. Nothing may
    call the run failed after that: a run that failed this way is started again."""
    toy_api.add("A")
    toy_api.add("B")

    async def cancel() -> None:
        await lose_the_lock(other)
        await cancel_run(other, create_session_factory(other), 1, reason="wrong window")

    decisions: list[TriageDecision] = []

    async def triaged(decision: TriageDecision) -> None:
        decisions.append(decision)

    health = HealthEvaluator(metrics=HealthMetrics(CollectorRegistry()), on_triage=triaged)
    env = at(run_env, toy_api, {"A": cancel})
    with pytest.raises(RunCancelledError, match="run 1 was cancelled by hand"):
        await run_pipeline(env, toy, kind=RunKind.SCHEDULED, verdicts=health)
    [run] = await _runs(run_env)
    assert (run.status, run.verdict) == (RunStatus.CANCELLED, None)
    assert run.stats["cancelled"]["reason"] == "wrong window"
    assert run.stats["fetch_outcomes"] == {"ok": 2}  # what it did stays known
    assert decisions == []
    assert asked(toy_api) == ["/changes", "/docs/A.json"]
    async with source_lock(other, 1, "toy_source"):
        pass


async def _cancel_by_hand(other: AsyncEngine) -> None:
    await lose_the_lock(other)
    await cancel_run(other, create_session_factory(other), 1, reason="wrong window")


def _watched() -> tuple[HealthEvaluator, list[TriageDecision]]:
    decisions: list[TriageDecision] = []

    async def triaged(decision: TriageDecision) -> None:
        decisions.append(decision)

    metrics = HealthMetrics(CollectorRegistry())
    return HealthEvaluator(metrics=metrics, on_triage=triaged), decisions


async def _assert_the_persons_end(env: RunEnvironment, decisions: list[TriageDecision]) -> None:
    [run] = await _runs(env)
    assert (run.status, run.error, run.verdict) == (RunStatus.CANCELLED, None, None)
    assert run.stats["cancelled"]["reason"] == "wrong window"
    assert decisions == [], "triage would run it again, or open an incident"


REPLIES: dict[str, tuple[str, int, dict[str, str]]] = {
    "a refusal": ("/docs/A.json", 403, {}),
    "a pause that is too long": ("/changes", 503, {"retry-after": "7200"}),
    "a list that is gone": ("/changes", 404, {}),
    "an error of the database": ("/docs/A.json", 200, {}),
    "a signal to stop": ("/docs/A.json", 200, {}),
}


@pytest.mark.parametrize("ending", REPLIES)
async def test_whatever_ends_a_run_that_a_person_cancelled_it_stays_cancelled(
    ending: str,
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    other: AsyncEngine,
) -> None:
    """The person cancels it while its last request is on its way, so what comes back ends the
    run before it looks at its lock again."""
    toy_api.add("A")
    toy_api.add("B")
    path, status, headers = REPLIES[ending]

    async def handle(request: httpx2.Request) -> httpx2.Response:
        if request.url.path != path:
            return await toy_api.handle(request)
        await _cancel_by_hand(other)
        if ending == "an error of the database":
            async with other.begin() as connection:
                await connection.execute(text("ALTER TABLE fetch_state RENAME TO gone"))
        if ending == "a signal to stop":
            running.cancel()
            await asyncio.sleep(0)
        return httpx2.Response(status, headers=headers, content=toy_api.documents["A"])

    health, decisions = _watched()
    env = replace(run_env, transport=httpx2.MockTransport(handle))
    running = asyncio.create_task(run_pipeline(env, toy, kind=RunKind.SCHEDULED, verdicts=health))
    with pytest.raises(RunCancelledError, match="run 1 was cancelled by hand"):
        await running
    await _assert_the_persons_end(run_env, decisions)
    async with run_env.session_factory() as session:
        [host] = await session.scalars(select(FetchHost).where(FetchHost.last_at.is_not(None)))
    assert (host.closed_at is not None) == (status == 403)  # a refusal still closes the portal


async def test_a_run_that_a_person_cancelled_before_its_publish_is_not_judged(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    other: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The run has just succeeded, and the lock goes with its connection before the publish."""
    toy_api.add("A")

    async def cancelled_first(*args: Any, **options: Any) -> Any:
        await _cancel_by_hand(other)
        return await publish_run(*args, **options)

    monkeypatch.setattr(pipeline_service, "publish_run", cancelled_first)
    health, decisions = _watched()
    with pytest.raises(RunCancelledError, match="run 1 was cancelled by hand"):
        await run_pipeline(run_env, toy, kind=RunKind.SCHEDULED, verdicts=health)
    await _assert_the_persons_end(run_env, decisions)


@pytest.mark.parametrize("deaths", [0, 1])
async def test_a_run_that_a_person_cancelled_is_not_published_again(
    deaths: int,
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    other: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Also not when it was quarantined for a publish that died too often (`deaths`)."""
    toy_api.add("A")
    await run_source(run_env, toy, kind=RunKind.MANUAL)  # succeeded, with no verdict
    pending = pipeline_service._pending

    async def cancelled_after(*args: Any) -> Any:
        found = await pending(*args)
        await _cancel_by_hand(other)
        return replace_attempts(found, deaths)

    def replace_attempts(found: Any, attempts: int) -> Any:
        return found._replace(attempts=attempts)

    monkeypatch.setattr(pipeline_service, "_pending", cancelled_after)
    health, decisions = _watched()
    again = await pipeline_service.republish_run(
        run_env, toy, 1, provider=health, retention=timedelta(days=3), limit=1
    )
    assert (again.status, again.publish) == ("not_pending", None)
    await _assert_the_persons_end(run_env, decisions)


async def test_the_check_of_the_runs_own_row_is_not_skipped_when_it_fails_once(
    run_env: RunEnvironment, toy: RegisteredSource, other: AsyncEngine
) -> None:
    await run_source(run_env, toy, kind=RunKind.MANUAL)  # run 1 is over: not `running`
    calls = 0

    def away_once() -> Any:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OperationalError("SELECT 1", {}, Exception("the database is starting up"))
        return run_env.session_factory()

    env = replace(run_env, session_factory=cast(Any, away_once))
    async with source_lock(run_env.engine, 1, "toy_source") as lock:
        await lose_the_lock(other)
        with pytest.raises(OperationalError):
            await _still_ours(env, lock, 1)
        for _ in range(2):  # and it stays so
            with pytest.raises(CallerReplacedError):
                await _still_ours(env, lock, 1)


async def test_a_run_replaced_after_its_last_request_does_not_succeed(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", other: AsyncEngine
) -> None:
    """Only a run that `succeeded` can be published."""
    toy_api.add("A")
    second = source_lock(other, 1, "toy_source")

    async def take_over() -> None:
        await lose_the_lock(other)
        await second.__aenter__()

    try:
        outcome = await run_source(at(run_env, toy_api, {"A": take_over}), toy)
    finally:
        await second.__aexit__(None, None, None)
    assert outcome.status == "failed"
    assert "--reuse-run 1" in (outcome.error or "")
    async with run_env.session_factory() as session:
        run = await session.get_one(Run, 1)
    assert run.error == outcome.error
    assert (run.stats["stopped"], run.stats["fetch_outcomes"]) == ("lock", {"ok": 2})


async def test_a_lock_lost_at_the_last_document_is_taken_again_before_the_publish(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", other: AsyncEngine
) -> None:
    """The sweep of dead publishes leaves a run alone while its lock is held."""
    toy_api.add("A")
    env = at(run_env, toy_api, {"A": lambda: lose_the_lock(other)})
    async with holding_source(env, toy) as lock:
        outcome = await run_source(env, toy, kind=RunKind.MANUAL, held=lock)
        assert outcome.status == "succeeded"
        with pytest.raises(SourceBusyError):
            async with source_lock(other, 1, "toy_source"):
                pass

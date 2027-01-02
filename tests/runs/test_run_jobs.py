"""procrastinate: one periodic job per enabled source, a lock per source, and a worker.

The queue-level half of "two concurrent run jobs for one source cannot both proceed":
run jobs for one source share procrastinate's `lock`, so a second worker cannot take a
job while the first is running one, and a `queueing_lock` keeps at most one waiting.
"""

import asyncio
import importlib.util
import json
import logging
import shutil
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any, cast

import httpx2
import pytest
from procrastinate import exceptions, periodic
from procrastinate.jobs import Job, Status
from prometheus_client import CollectorRegistry
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from lawc.collectors.base import Route
from lawc.collectors.registry import RegisteredSource, Registry, load_source_package
from lawc.config import Settings
from lawc.db.models import ChangeEvent, FetchState, Run, RunKind, RunStatus, RunVerdict, Source
from lawc.db.models.healer import AgentSession, AgentSessionStatus
from lawc.db.models.staging import StagedItem, StagedItemKind
from lawc.fetch import ManualClock
from lawc.healer.bundle import BundleBuilder
from lawc.healer.driver import HealDriver
from lawc.healer.github import GitHubApp
from lawc.healer.incidents import (
    IncidentMetrics,
    IncidentRecord,
    IncidentState,
    IncidentTracker,
    SqlIncidentStore,
    StaleIncidentError,
)
from lawc.healer.sandbox import SandboxConfigError
from lawc.health import HealthEvaluator, HealthMetrics
from lawc.health.checks import Check
from lawc.health.triage import DRIFT, TRANSIENT, Action, TriageDecision
from lawc.pipeline import Verdict, run_pipeline
from lawc.pipeline.verdicts import RunReview
from lawc.runs import jobs as jobs_module
from lawc.runs.cancel import RunCancelledError
from lawc.runs.jobs import (
    AGAIN_TASK,
    HEAL_QUEUE,
    HEAL_TASK,
    QUEUE,
    RETENTION_BATCH,
    RETENTION_CRON,
    RETENTION_MAX_BATCHES,
    RETENTION_TASK,
    RUN_TASK,
    SCHEDULED_TASK,
    STALLED_TASK,
    TRIAGE_QUEUE,
    TRIAGE_TASK,
    VERDICT_CHECKS,
    VERDICT_WAIT_SECONDS,
    HealerRuntime,
    Maintenance,
    RunApp,
    _automatic_run,
    _StoredRun,
    carry_out_triage,
    conninfo_from_url,
    create_app,
    decision_from_json,
    decision_to_json,
    defer_run,
    defer_triage,
    heal_incident,
    heal_lock,
    next_route,
    prune_staged_items,
    recent_failures,
    rerun_delay,
    run_lock,
)
from lawc.runs.locking import source_lock
from lawc.runs.service import RunEnvironment, ensure_source

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi


@pytest.fixture
def enabled_toy(toy: RegisteredSource, tmp_path: Path) -> RegisteredSource:
    """A copy of the toy source with `enabled = true`."""
    target = tmp_path / "toy_source"
    shutil.copytree(toy.path, target, ignore=shutil.ignore_patterns("__pycache__"))
    toml = target / "source.toml"
    toml.write_text(
        toml.read_text(encoding="utf-8").replace("enabled = false", "enabled = true"),
        encoding="utf-8",
    )
    return load_source_package(target)


@pytest.fixture
async def app(
    fresh_database_url: str, run_env: RunEnvironment, enabled_toy: RegisteredSource
) -> AsyncIterator[RunApp]:
    registry = Registry([enabled_toy])
    app = create_app(
        conninfo=conninfo_from_url(fresh_database_url),
        registry=registry,
        environment=lambda: run_env,
    )
    async with app.open_async():
        yield app


@pytest.fixture
def app_without_database(enabled_toy: RegisteredSource) -> RunApp:
    registry = Registry([enabled_toy])
    return create_app(conninfo="postgresql://unused/x", registry=registry, environment=None)


def test_conninfo_drops_the_sqlalchemy_driver() -> None:
    url = "postgresql+psycopg://lawc:secret@localhost:15432/lawc"
    assert conninfo_from_url(url) == "postgresql://lawc:secret@localhost:15432/lawc"


def test_one_periodic_job_per_enabled_source(
    enabled_toy: RegisteredSource, toy: RegisteredSource, tmp_path: Path
) -> None:
    disabled_dir = tmp_path / "other" / "toy_off"
    shutil.copytree(toy.path, disabled_dir, ignore=shutil.ignore_patterns("__pycache__"))
    toml = disabled_dir / "source.toml"
    toml.write_text(
        toml.read_text(encoding="utf-8").replace('key = "toy_source"', 'key = "toy_off"'),
        encoding="utf-8",
    )
    registry = Registry([enabled_toy, load_source_package(disabled_dir)])
    app = create_app(conninfo="postgresql://unused/x", registry=registry, environment=None)

    periodic = app.periodic_registry.periodic_tasks
    assert list(periodic) == [(SCHEDULED_TASK, "toy_source")]
    task = periodic[(SCHEDULED_TASK, "toy_source")]
    assert task.cron == "30 4 * * *"
    assert task.tzinfo is not None and str(task.tzinfo) == "Europe/Amsterdam"
    assert task.configure_kwargs["lock"] == run_lock("toy_source")
    assert task.configure_kwargs["queueing_lock"] == run_lock("toy_source")
    assert task.configure_kwargs["task_kwargs"] == {"source": "toy_source"}
    assert {RUN_TASK, SCHEDULED_TASK} <= set(app.tasks)
    assert app.tasks[RUN_TASK].queue == QUEUE


@pytest.mark.parametrize(
    ("minute", "due"), [(None, False), (29, False), (31, True), (39, True), (41, False)]
)
def test_the_hour_of_the_day_queues_no_run_in_a_test(
    app_without_database: RunApp, minute: int | None, due: bool
) -> None:
    """`None` is the clock that every test has (`tests/conftest.py`). The others show what the
    real clock did: a worker that starts up to ten minutes after 04:30 queues the day's run."""
    now = vars(periodic)["time"].time()
    if minute is not None:
        now = datetime(2027, 1, 2, 3, minute, tzinfo=UTC).timestamp()
    deferrer = periodic.PeriodicDeferrer(app_without_database.periodic_registry)
    queued = [task.task.name for task, _ in deferrer.get_previous_tasks(at=now)]
    assert queued == ([SCHEDULED_TASK] if due else [])


def test_without_a_schedule_the_other_jobs_stay(enabled_toy: RegisteredSource) -> None:
    """A local stack: a run asked for by hand is queued and taken as before."""
    app = create_app(
        conninfo="postgresql://unused/x",
        registry=Registry([enabled_toy]),
        environment=None,
        maintenance=Maintenance(settings=Settings(_env_file=None), sessions=async_sessionmaker()),
        schedule_sources=False,
    )
    assert {task for task, _ in app.periodic_registry.periodic_tasks} == {
        STALLED_TASK,
        RETENTION_TASK,
    }
    assert {RUN_TASK, SCHEDULED_TASK} <= set(app.tasks)


async def test_a_second_worker_cannot_take_a_run_of_a_running_source(app: RunApp) -> None:
    first_id = await defer_run(app, "toy_source", kind=RunKind.MANUAL)
    worker_a = await app.job_manager.register_worker()
    worker_b = await app.job_manager.register_worker()

    taken = await app.job_manager.fetch_job(queues=None, worker_id=worker_a)
    assert taken is not None and taken.id == first_id
    # The source's run is in progress; a new request for it may wait, but not start.
    second_id = await defer_run(app, "toy_source", kind=RunKind.MANUAL)
    assert await app.job_manager.fetch_job(queues=None, worker_id=worker_b) is None

    await app.job_manager.finish_job(taken, status=Status.SUCCEEDED, delete_job=False)
    after = await app.job_manager.fetch_job(queues=None, worker_id=worker_b)
    assert after is not None and after.id == second_id


async def test_at_most_one_run_waits_per_source(app: RunApp) -> None:
    await defer_run(app, "toy_source")
    with pytest.raises(exceptions.AlreadyEnqueued):
        await defer_run(app, "toy_source")


async def test_an_unknown_source_is_refused_before_queueing(app: RunApp) -> None:
    with pytest.raises(KeyError, match="nope"):
        await defer_run(app, "nope")


async def test_the_worker_runs_a_queued_run(
    app: RunApp, run_env: RunEnvironment, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    await defer_run(app, "toy_source", kind=RunKind.MANUAL, route="all")

    await app.run_worker_async(wait=False, install_signal_handlers=False, listen_notify=False)

    async with run_env.session_factory() as session:
        runs = list((await session.scalars(select(Run))).all())
    assert [(r.kind, r.status, r.parsed_count) for r in runs] == [("manual", "succeeded", 1)]
    assert runs[0].stats["route"] == "all"
    # Queued runs go through the pipeline: judged, then published.
    assert runs[0].verdict == "publishable"
    async with run_env.session_factory() as session:
        assert list((await session.scalars(select(ChangeEvent.kind))).all()) == ["added"]
    jobs = await app.job_manager.list_jobs_async()
    assert [job.status for job in jobs] == ["succeeded"]


async def test_the_scheduled_task_runs_as_scheduled(
    app: RunApp, run_env: RunEnvironment, toy_api: "ToyApi"
) -> None:
    task = app.tasks[SCHEDULED_TASK]
    await task.configure(
        lock=run_lock("toy_source"), task_kwargs={"source": "toy_source"}
    ).defer_async(timestamp=1_800_000_000)

    await app.run_worker_async(wait=False, install_signal_handlers=False, listen_notify=False)

    async with run_env.session_factory() as session:
        runs = list((await session.scalars(select(Run))).all())
    assert [(run.kind, run.verdict) for run in runs] == [("scheduled", "publishable")]


@pytest.mark.parametrize("scheduled", [True, False])
async def test_a_job_publishes_no_more_than_the_first_batch(
    app: RunApp,
    run_env: RunEnvironment,
    toy_api: "ToyApi",
    batch_of_two: str,
    scheduled: bool,
) -> None:
    """A run on schedule, and one that somebody queued (`lawc run --defer`)."""
    for name in "ABC":
        toy_api.add(name)
    if scheduled:
        task = app.tasks[SCHEDULED_TASK]
        await task.configure(
            lock=run_lock("toy_source"), task_kwargs={"source": "toy_source"}
        ).defer_async(timestamp=1_800_000_000)
    else:
        await defer_run(app, "toy_source")
    await app.run_worker_async(wait=False, install_signal_handlers=False, listen_notify=False)
    async with run_env.session_factory() as session:
        [run] = list((await session.scalars(select(Run))).all())
        assert list((await session.scalars(select(ChangeEvent))).all()) == []
    assert run.verdict == "held" and (run.verdict_reason or "").startswith(batch_of_two)


async def test_the_app_uses_the_verdict_provider_it_is_given(
    fresh_database_url: str,
    run_env: RunEnvironment,
    enabled_toy: RegisteredSource,
    toy_api: "ToyApi",
) -> None:
    class Quarantine:
        async def judge(self, review: RunReview) -> Verdict:
            return Verdict(RunVerdict.QUARANTINED, "W10 says no")

    app = create_app(
        conninfo=conninfo_from_url(fresh_database_url),
        registry=Registry([enabled_toy]),
        environment=lambda: run_env,
        verdicts=Quarantine(),
    )
    toy_api.add("A")
    async with app.open_async():
        await defer_run(app, "toy_source")
        await app.run_worker_async(wait=False, install_signal_handlers=False, listen_notify=False)
    async with run_env.session_factory() as session:
        [run] = list((await session.scalars(select(Run))).all())
        assert list((await session.scalars(select(ChangeEvent))).all()) == []
    assert (run.verdict, run.verdict_reason) == ("quarantined", "W10 says no")


async def test_a_job_that_finds_the_source_busy_ends_without_a_run(
    app: RunApp, run_env: RunEnvironment, enabled_toy: RegisteredSource
) -> None:
    # An inline `lawc run` holds the run lock; the queued job must not start a second run.
    source_id = await ensure_source(run_env, enabled_toy)
    await defer_run(app, "toy_source")
    async with source_lock(run_env.engine, source_id, "toy_source"):
        await app.run_worker_async(wait=False, install_signal_handlers=False, listen_notify=False)

    async with run_env.session_factory() as session:
        assert list((await session.scalars(select(Run))).all()) == []
    assert [job.status for job in await app.job_manager.list_jobs_async()] == ["succeeded"]


async def test_a_job_whose_run_was_cancelled_by_hand_ends_and_is_not_run_again(
    app: RunApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def cancelled(*args: object, **options: object) -> None:
        raise RunCancelledError(7)

    monkeypatch.setattr("lawc.runs.jobs.run_pipeline", cancelled)
    await defer_run(app, "toy_source")
    await app.run_worker_async(wait=False, install_signal_handlers=False, listen_notify=False)
    assert [job.status for job in await app.job_manager.list_jobs_async()] == ["succeeded"]


async def test_a_queued_backfill_runs_its_window(
    app: RunApp, run_env: RunEnvironment, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    window = (date(2020, 1, 1), date(2020, 1, 31))
    await defer_run(app, "toy_source", kind=RunKind.BACKFILL, window=window)
    await app.run_worker_async(wait=False, install_signal_handlers=False, listen_notify=False)

    async with run_env.session_factory() as session:
        [run] = list((await session.scalars(select(Run))).all())
    assert (run.kind, run.stats["window"]) == ("backfill", ["2020-01-01", "2020-01-31"])


async def test_an_app_built_to_defer_cannot_run_jobs(
    fresh_database_url: str, enabled_toy: RegisteredSource
) -> None:
    app = create_app(
        conninfo=conninfo_from_url(fresh_database_url),
        registry=Registry([enabled_toy]),
        environment=None,
    )
    async with app.open_async():
        await defer_run(app, "toy_source")
        await app.run_worker_async(wait=False, install_signal_handlers=False, listen_notify=False)
        assert [job.status for job in await app.job_manager.list_jobs_async()] == ["failed"]


async def test_a_204_is_recorded_as_no_content_in_fetch_state_and_the_runs_stats(
    app: RunApp, run_env: RunEnvironment, toy_api: "ToyApi"
) -> None:
    # Plan §10: a 204 the host does not declare is `no_content`, not `error`, both in the
    # run's fetch outcomes (what W10 reads) and in fetch_state (migration 0007).
    toy_api.add("A")
    toy_api.add("B")
    toy_api.statuses["B"] = 204
    await defer_run(app, "toy_source", route="all")
    await app.run_worker_async(wait=False, install_signal_handlers=False, listen_notify=False)

    async with run_env.session_factory() as session:
        [run] = list((await session.scalars(select(Run))).all())
        states = {
            state.url.rsplit("/", 1)[-1]: state.last_outcome
            for state in (await session.scalars(select(FetchState))).all()
        }
    assert run.stats["fetch_outcomes"].get("no_content") == 1
    assert "error" not in run.stats["fetch_outcomes"]
    assert states["B.json"] == "no_content"
    assert states["A.json"] == "ok"


# --- W12: the triage job, automatic runs and heal jobs ------------------------------- #
#
# The healer's runtime here is the worker's, with the gauge on a registry of its own and
# a stub heal driver (nothing calls Anthropic, GitHub or Docker). Triage decisions are
# built by hand for runs stored with the matching verdict, except where a test runs the
# real pipeline to show the hook and the job together.

REASON = "quarantined: expression.title blank in 100% of documents"


@dataclass
class StubDriver:
    """The heal driver, minus the session: it records the incident and moves it on."""

    tracker: IncidentTracker
    healed: list[str] = field(default_factory=list)
    gate: asyncio.Event | None = None

    async def heal(self, incident: IncidentRecord) -> IncidentRecord:
        self.healed.append(incident.key)
        moved = await self.tracker.transition(
            incident, IncidentState.INVESTIGATING, detail="stub session"
        )
        if self.gate is not None:
            await self.gate.wait()
        return await self.tracker.transition(moved, IncidentState.UNHEALED, detail="stub")


@pytest.fixture
def healer(run_env: RunEnvironment) -> HealerRuntime:
    """The healer's runtime, healer switched off (the default); a test may switch it on."""
    tracker = IncidentTracker(
        SqlIncidentStore(run_env.session_factory), metrics=IncidentMetrics(CollectorRegistry())
    )
    driver = StubDriver(tracker)
    return HealerRuntime(
        settings=Settings(_env_file=None),
        sessions=run_env.session_factory,
        tracker=tracker,
        build_driver=lambda: driver,
    )


def switch_on(healer: HealerRuntime) -> None:
    healer.settings = Settings(_env_file=None, healer_enabled=True)


@pytest.fixture
async def healer_app(
    fresh_database_url: str,
    run_env: RunEnvironment,
    enabled_toy: RegisteredSource,
    healer: HealerRuntime,
) -> AsyncIterator[RunApp]:
    app = create_app(
        conninfo=conninfo_from_url(fresh_database_url),
        registry=Registry([enabled_toy]),
        environment=lambda: run_env,
        healer=lambda: healer,
    )
    async with app.open_async():
        yield app


async def stored_run(
    run_env: RunEnvironment,
    source: RegisteredSource,
    *,
    verdict: RunVerdict | None = RunVerdict.QUARANTINED,
    reason: str | None = REASON,
    kind: RunKind = RunKind.SCHEDULED,
    started_at: datetime | None = None,
    stats: dict[str, Any] | None = None,
) -> int:
    """A finished run of the source, stored with `verdict` (None: not judged yet)."""
    source_id = await ensure_source(run_env, source)
    now = datetime.now(UTC)
    async with run_env.session_factory.begin() as session:
        run = Run(
            source_id=source_id,
            kind=kind,
            status=RunStatus.SUCCEEDED,
            started_at=started_at or now,
            finished_at=now,
            verdict=verdict,
            verdict_reason=reason,
            stats=stats or {},
        )
        session.add(run)
        await session.flush()
        return run.id


def drift(run_id: int, *, route: str | None = "changes") -> TriageDecision:
    return TriageDecision(
        run_id=run_id,
        source_key="toy_source",
        verdict=RunVerdict.QUARANTINED,
        reason=REASON,
        actions=DRIFT,
        checks=(Check.NULL_RATE,),
        route=route,
        transient=False,
    )


def transient(run_id: int, *, route: str | None = "changes") -> TriageDecision:
    return replace(drift(run_id, route=route), actions=TRANSIENT, transient=True)


async def jobs_of(app: RunApp, task: str) -> list[Job]:
    return list(await app.job_manager.list_jobs_async(task=task))


def test_a_decision_survives_the_job_queue() -> None:
    decision = transient(7, route=None)
    assert decision_from_json(json.loads(json.dumps(decision_to_json(decision)))) == decision
    assert decision_from_json(decision_to_json(drift(8))) == drift(8)


def test_the_fallback_is_the_next_route_in_the_collectors_order(
    enabled_toy: RegisteredSource,
) -> None:
    assert [route.name for route in enabled_toy.create().routes()] == ["changes", "all"]
    assert next_route(enabled_toy, "changes") == "all"
    assert next_route(enabled_toy, None) == "all"  # no route recorded: it was the primary
    assert next_route(enabled_toy, "all") is None  # none is left


@dataclass
class _Routed:
    """A collector with the given routes, for `next_route`: nothing else is called."""

    listed: tuple[Route, ...]

    def routes(self) -> tuple[Route, ...]:
        return self.listed


@dataclass
class _RoutedSource:
    collector: _Routed

    def create(self) -> _Routed:
        return self.collector


def test_the_fallback_never_is_a_backfill_only_route() -> None:
    """W32: a route that can only backfill cannot rerun a day, so the fallback skips it
    and takes the next route that discovers. A route that discovers and also backfills
    (eu_cellar's `sparql`) stays a fallback."""
    routes = (
        Route("primary", "", ("h",)),
        Route("history", "", ("h",), backfill=True, discover=False),
        Route("sweep", "", ("h",), backfill=True),
        Route("history-2", "", ("h",), backfill=True, discover=False),
    )
    source = cast(RegisteredSource, _RoutedSource(_Routed(routes)))
    assert next_route(source, "primary") == "sweep"
    assert next_route(source, None) == "sweep"
    assert next_route(source, "sweep") is None  # only backfill-only routes are left
    eu_cellar = Registry.discover().get("eu_cellar")
    assert next_route(eu_cellar, "feed") == "sparql"
    assert next_route(eu_cellar, "sparql") is None


def test_automatic_runs_back_off_and_stop_at_the_limit() -> None:
    settings = Settings(_env_file=None)
    assert (settings.healer_retry_limit, settings.healer_retry_delay_seconds) == (3, 300)
    assert [rerun_delay(n, settings) for n in (1, 2, 3, 4, 9)] == [300, 600, 1200, None, None]
    capped = Settings(_env_file=None, healer_retry_limit=20, healer_retry_window_seconds=3600)
    assert rerun_delay(10, capped) == 3600  # never later than the window
    assert rerun_delay(1, Settings(_env_file=None, healer_retry_limit=0)) is None


def test_the_healers_tasks_have_queues_of_their_own(enabled_toy: RegisteredSource) -> None:
    app = create_app(
        conninfo="postgresql://unused/x", registry=Registry([enabled_toy]), environment=None
    )
    assert app.tasks[TRIAGE_TASK].queue == TRIAGE_QUEUE
    assert app.tasks[HEAL_TASK].queue == HEAL_QUEUE
    assert len({QUEUE, TRIAGE_QUEUE, HEAL_QUEUE}) == 3


def test_only_an_app_with_a_healer_gives_the_evaluator_its_hook(
    enabled_toy: RegisteredSource,
) -> None:
    without = HealthEvaluator()
    create_app(
        conninfo="postgresql://unused/x",
        registry=Registry([enabled_toy]),
        environment=None,
        verdicts=without,
    )
    assert without.on_triage is None
    hooked = HealthEvaluator()
    create_app(
        conninfo="postgresql://unused/x",
        registry=Registry([enabled_toy]),
        environment=None,
        verdicts=hooked,
        healer=lambda: pytest.fail("the hook must not build the runtime"),
    )
    assert hooked.on_triage is not None


async def test_the_hook_queues_triage_and_the_job_heals_after_the_publish(
    healer_app: RunApp,
    healer: HealerRuntime,
    run_env: RunEnvironment,
    enabled_toy: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # An incident is open for the source; the next run publishes, through the real
    # pipeline and W10's evaluator, so its triage job closes the incident.
    monkeypatch.setattr(jobs_module, "FIRST_CHECK_SECONDS", 0)
    failed = await stored_run(run_env, enabled_toy)
    opened = await healer.tracker.on_triage(drift(failed))
    assert opened is not None
    toy_api.add("A")
    await defer_run(healer_app, "toy_source", route="all")

    await healer_app.run_worker_async(
        wait=False, install_signal_handlers=False, listen_notify=False
    )

    [triage_job] = await jobs_of(healer_app, TRIAGE_TASK)
    assert (triage_job.status, triage_job.queue) == ("succeeded", TRIAGE_QUEUE)
    assert decision_from_json(triage_job.task_kwargs["decision"]).verdict == "publishable"  # type: ignore[arg-type]
    closed = await healer.tracker.store.get(opened.key)
    assert closed is not None and closed.state is IncidentState.HEALED
    assert await jobs_of(healer_app, HEAL_TASK) == []


async def test_a_publish_that_failed_closed_after_the_hook_changes_nothing(
    fresh_database_url: str,
    healer: HealerRuntime,
    run_env: RunEnvironment,
    enabled_toy: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The hook queued a `publishable` decision, then the provider failed: the run is
    # stored quarantined, so the triage job must not act on the decision.
    monkeypatch.setattr(jobs_module, "FIRST_CHECK_SECONDS", 0)

    class BreaksAfterTheHook(HealthEvaluator):
        async def judge(self, review: RunReview) -> Verdict:
            await super().judge(review)
            msg = "the provider broke after the hook"
            raise RuntimeError(msg)

    switch_on(healer)
    opened = await healer.tracker.on_triage(drift(await stored_run(run_env, enabled_toy)))
    assert opened is not None
    app = create_app(
        conninfo=conninfo_from_url(fresh_database_url),
        registry=Registry([enabled_toy]),
        environment=lambda: run_env,
        verdicts=BreaksAfterTheHook(),
        healer=lambda: healer,
    )
    toy_api.add("A")
    async with app.open_async():
        await defer_run(app, "toy_source", route="all")
        await app.run_worker_async(wait=False, install_signal_handlers=False, listen_notify=False)
        [triage_job] = await jobs_of(app, TRIAGE_TASK)
        runs = await jobs_of(app, RUN_TASK)
        heals = await jobs_of(app, HEAL_TASK)
    assert triage_job.status == "succeeded"
    assert decision_from_json(triage_job.task_kwargs["decision"]).verdict == "publishable"  # type: ignore[arg-type]
    async with run_env.session_factory() as session:
        stored = (await session.scalars(select(Run).order_by(Run.id.desc()))).first()
    assert stored is not None and stored.verdict == "quarantined"
    # The incident is not healed, no run is queued, and no heal.
    still = await healer.tracker.store.get(opened.key)
    assert still is not None and still.state is IncidentState.OPEN
    assert [job.status for job in runs] == ["succeeded"]  # the first run only
    assert heals == []


async def test_a_verdict_not_stored_yet_is_waited_for_then_dropped(
    healer_app: RunApp,
    healer: HealerRuntime,
    run_env: RunEnvironment,
    enabled_toy: RegisteredSource,
) -> None:
    run_id = await stored_run(run_env, enabled_toy, verdict=None, reason=None)
    decision = drift(run_id)

    waiting = await carry_out_triage(healer_app, healer, decision)

    assert waiting["status"] == "verdict_pending"
    [again] = await jobs_of(healer_app, TRIAGE_TASK)
    assert again.task_kwargs["attempt"] == 1
    assert again.queueing_lock == f"lawc.triage:{run_id}"
    assert again.scheduled_at is not None
    assert again.scheduled_at > datetime.now(UTC) + timedelta(seconds=VERDICT_WAIT_SECONDS - 5)
    # The publish rolled back: the last look drops the decision, and nothing happened.
    last = await carry_out_triage(healer_app, healer, decision, attempt=VERDICT_CHECKS - 1)
    assert last["status"] == "no_verdict"
    assert await healer.tracker.store.active_for("toy_source") is None
    assert await jobs_of(healer_app, RUN_TASK) == []
    assert len(await jobs_of(healer_app, TRIAGE_TASK)) == 1


async def test_with_the_healer_off_triage_opens_the_incident_and_queues_the_fallback(
    healer_app: RunApp,
    healer: HealerRuntime,
    run_env: RunEnvironment,
    enabled_toy: RegisteredSource,
) -> None:
    # The kill switch gates heal jobs only: incidents and automatic runs go on.
    assert healer.settings.healer_enabled is False
    run_id = await stored_run(run_env, enabled_toy)

    result = await carry_out_triage(healer_app, healer, drift(run_id, route="changes"))

    incident = await healer.tracker.store.active_for("toy_source")
    assert incident is not None and incident.state is IncidentState.OPEN
    assert result["heal"] == "healer_off"
    [rerun] = await jobs_of(healer_app, RUN_TASK)
    assert rerun.task_kwargs == {"source": "toy_source", "kind": "scheduled", "route": "all"}
    assert rerun.lock == rerun.queueing_lock == run_lock("toy_source")
    assert rerun.scheduled_at is not None
    assert rerun.scheduled_at > datetime.now(UTC) + timedelta(seconds=250)  # 300 s back-off
    assert await jobs_of(healer_app, HEAL_TASK) == []


async def test_with_the_healer_off_a_transient_failure_is_retried_on_its_route(
    healer_app: RunApp,
    healer: HealerRuntime,
    run_env: RunEnvironment,
    enabled_toy: RegisteredSource,
) -> None:
    run_id = await stored_run(run_env, enabled_toy)
    decision = transient(run_id, route="all")
    await carry_out_triage(healer_app, healer, decision)
    [rerun] = await jobs_of(healer_app, RUN_TASK)
    assert rerun.task_kwargs["route"] == "all"
    assert await healer.tracker.store.active_for("toy_source") is None  # no incident
    assert await jobs_of(healer_app, HEAL_TASK) == []


# --- a run that got too little (W77) --------------------------------------------------- #

TOO_FEW = {"short": {"why": "missing", "due": 30, "back": 20, "missing": ["W1"]}}


async def short_run(
    run_env: RunEnvironment, source: RegisteredSource, **arguments: Any
) -> TriageDecision:
    """The decision about a published run that missed known documents, stored with its row."""
    arguments = {"verdict": RunVerdict.PUBLISHABLE, "stats": TOO_FEW, **arguments}
    return replace(
        drift(await stored_run(run_env, source, **arguments)),
        verdict=RunVerdict.PUBLISHABLE,
        actions=(Action.RETRY,),
        checks=(),
        short=True,
    )


def test_a_decision_queued_before_short_runs_still_loads() -> None:
    decision = replace(drift(7), short=True)
    data = decision_to_json(decision)
    assert decision_from_json(json.loads(json.dumps(data))) == decision
    del data["short"]
    assert decision_from_json(data) == drift(7)


async def test_a_short_daily_run_is_made_again_once_after_three_hours(
    healer_app: RunApp,
    healer: HealerRuntime,
    run_env: RunEnvironment,
    enabled_toy: RegisteredSource,
) -> None:
    """On the same route, as a daily run. While it waits it holds no lock of the source, so a
    publish of the source goes on; then it takes the lock as every run does."""
    decision = await short_run(run_env, enabled_toy)
    result = await carry_out_triage(healer_app, healer, decision)
    assert result["rerun"]["status"] == "queued"
    assert await jobs_of(healer_app, RUN_TASK) == []
    [waiting] = await jobs_of(healer_app, AGAIN_TASK)
    assert (waiting.lock, waiting.queue) == (None, "healer-triage")
    assert waiting.scheduled_at is not None
    wait = waiting.scheduled_at - datetime.now(UTC)
    assert timedelta(hours=2, minutes=59) < wait <= timedelta(hours=3)
    twice = await carry_out_triage(healer_app, healer, decision)
    assert twice["rerun"]["status"] == "already_waiting"

    await healer_app.tasks[AGAIN_TASK](**waiting.task_kwargs)
    [rerun] = await jobs_of(healer_app, RUN_TASK)
    assert rerun.task_kwargs == {
        "source": "toy_source",
        "kind": "scheduled",
        "route": "changes",
        "again_after": decision.run_id,
    }
    assert rerun.lock == rerun.queueing_lock == run_lock("toy_source")
    await healer_app.tasks[AGAIN_TASK](**waiting.task_kwargs)  # a run waits already: no error
    assert len(await jobs_of(healer_app, RUN_TASK)) == 1


async def test_a_source_switched_off_meanwhile_is_not_made_again(
    healer_app: RunApp, enabled_toy: RegisteredSource
) -> None:
    config = enabled_toy.config.model_copy(update={"enabled": False})
    healer_app.registry = Registry([replace(enabled_toy, config=config)])
    result = await healer_app.tasks[AGAIN_TASK](source="toy_source", route=None, again_after=1)
    assert result["status"] == "switched_off"
    assert await jobs_of(healer_app, RUN_TASK) == []


@pytest.mark.parametrize("decide", [transient, drift])
async def test_the_retry_of_a_run_made_once_more_is_not_made_again_either(
    healer_app: RunApp,
    healer: HealerRuntime,
    run_env: RunEnvironment,
    enabled_toy: RegisteredSource,
    decide: Callable[[int], TriageDecision],
) -> None:
    """A quarantined second run is retried as any other, and its retry still names the first run.
    Without that a retry that is short would start another one."""
    second = await stored_run(run_env, enabled_toy, stats={"again_after": 41})
    result = await carry_out_triage(healer_app, healer, decide(second))
    assert result["rerun"]["status"] == "queued"
    [rerun] = await jobs_of(healer_app, RUN_TASK)
    assert rerun.task_kwargs["again_after"] == 41


async def test_a_run_made_once_more_says_so_in_its_row(
    app: RunApp, run_env: RunEnvironment, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    await defer_run(app, "toy_source", kind=RunKind.SCHEDULED, again_after=41)
    await app.run_worker_async(wait=False, install_signal_handlers=False, listen_notify=False)
    async with run_env.session_factory() as session:
        stats = (await session.scalars(select(Run.stats))).one()
    assert stats["again_after"] == 41


@pytest.mark.parametrize("earlier", ["blocked", "waiting", "switched-off"])
async def test_a_short_run_is_not_always_made_again(
    healer_app: RunApp,
    healer: HealerRuntime,
    run_env: RunEnvironment,
    enabled_toy: RegisteredSource,
    earlier: str,
) -> None:
    now = datetime.now(UTC)
    expected = {"blocked": "blocked", "waiting": "already_waiting", "switched-off": "spent"}
    if earlier == "blocked":
        await stored_run(
            run_env, enabled_toy, verdict=RunVerdict.BLOCKED, started_at=now - timedelta(hours=1)
        )
    elif earlier == "waiting":
        await carry_out_triage(healer_app, healer, await short_run(run_env, enabled_toy))
    else:
        healer.settings = healer.settings.model_copy(update={"healer_retry_limit": 0})
    decision = await short_run(run_env, enabled_toy)
    result = await carry_out_triage(healer_app, healer, decision)
    assert result["rerun"]["status"] == expected.get(earlier, "queued")


async def test_a_short_run_does_not_reset_the_count_of_failures(
    run_env: RunEnvironment, enabled_toy: RegisteredSource
) -> None:
    now = datetime.now(UTC)
    await stored_run(run_env, enabled_toy, started_at=now - timedelta(hours=2))
    await short_run(run_env, enabled_toy, started_at=now - timedelta(hours=1))
    since = now - timedelta(hours=6)
    failures = await recent_failures(run_env.session_factory, "toy_source", since=since)
    assert failures.quarantined == 1


@pytest.mark.parametrize("state", [IncidentState.OPEN, IncidentState.UNHEALED])
async def test_an_open_incident_over_an_empty_weekend_costs_nothing(
    healer_app: RunApp,
    healer: HealerRuntime,
    run_env: RunEnvironment,
    enabled_toy: RegisteredSource,
    state: IncidentState,
) -> None:
    """No second paid session and no repeated message: the incident's row does not change,
    and the alert is one per state."""
    switch_on(healer)
    friday = datetime.now(UTC) - timedelta(days=2, hours=1)
    broken = drift(await stored_run(run_env, enabled_toy, started_at=friday))
    opened = await healer.tracker.on_triage(broken)
    assert opened is not None
    if state is IncidentState.UNHEALED:
        opened = await healer.tracker.transition(opened, IncidentState.INVESTIGATING, detail="1")
        opened = await healer.tracker.transition(opened, state, detail="no fix", attempts=1)
    for day in (2, 1):
        empty = await short_run(
            run_env, enabled_toy, started_at=datetime.now(UTC) - timedelta(days=day)
        )
        result = await carry_out_triage(healer_app, healer, replace(empty, actions=()))
        assert (result["incident"], result["rerun"], result["heal"]) == (None, None, None)
    assert await healer.tracker.store.active_for("toy_source") == opened
    assert await jobs_of(healer_app, HEAL_TASK) == []
    assert await jobs_of(healer_app, RUN_TASK) == []


SRU_HOST = "repository.overheid.nl"  # nl_op's
BWB_SRU_HOST = "zoekservice.overheid.nl"
FILES_HOST = "repository.officiele-overheidspublicaties.nl"


def test_a_decision_queued_before_the_failing_host_was_recorded_still_loads() -> None:
    decision = replace(transient(7), failing_host=SRU_HOST)
    data = decision_to_json(decision)
    assert decision_from_json(json.loads(json.dumps(data))) == decision
    del data["failing_host"]
    assert decision_from_json(data) == transient(7)


def test_the_fallback_avoids_a_failing_host() -> None:
    """W46: a route that needs the failing host fails the same way, so it is skipped."""
    registry = Registry.discover()
    nl_op, nl_bwb = registry.get("nl_op"), registry.get("nl_bwb")
    assert next_route(nl_op, "events", avoid=SRU_HOST) == "event-files"
    assert next_route(nl_bwb, "events", avoid=BWB_SRU_HOST) == "manifests"
    # Every route downloads its documents from the repository's file host.
    assert next_route(nl_op, "events", avoid=FILES_HOST) is None
    assert next_route(nl_bwb, "events", avoid=FILES_HOST) is None
    # Drift names no host: the order is as before.
    assert next_route(nl_op, "events") == "sru"
    assert next_route(nl_bwb, "events") == "sru"


def test_the_fallback_skips_a_route_that_does_not_reach_the_window() -> None:
    """W46: `event-files` reads at most 31 days back, and would leave out the rest."""
    nl_op = Registry.discover().get("nl_op")
    month = timedelta(days=31)
    assert next_route(nl_op, "events", avoid=SRU_HOST, reach=month) == "event-files"
    longer = month + timedelta(minutes=1)
    assert next_route(nl_op, "events", avoid=SRU_HOST, reach=longer) is None
    assert next_route(nl_op, "events", reach=longer) == "sru"  # it has no limit
    assert next_route(nl_op, "sru", reach=longer) is None


@pytest.fixture
async def op_app(
    fresh_database_url: str, run_env: RunEnvironment, healer: HealerRuntime
) -> AsyncIterator[RunApp]:
    """The worker's app with the real nl_op source: its three routes and two hosts."""
    app = create_app(
        conninfo=conninfo_from_url(fresh_database_url),
        registry=Registry([Registry.discover().get("nl_op")]),
        environment=lambda: run_env,
        healer=lambda: healer,
    )
    async with app.open_async():
        yield app


async def op_failure(
    app: RunApp,
    healer: HealerRuntime,
    run_env: RunEnvironment,
    *,
    host: str | None = SRU_HOST,
    route: str = "events",
    kind: RunKind = RunKind.SCHEDULED,
) -> dict[str, object]:
    """Triage one more transient failure of nl_op, and take its queued run away again."""
    source = app.registry.get("nl_op")
    run_id = await stored_run(run_env, source, kind=kind)
    decision = replace(transient(run_id, route=route), source_key="nl_op", failing_host=host)
    rerun = (await carry_out_triage(app, healer, decision))["rerun"]
    assert isinstance(rerun, dict)
    for job in await jobs_of(app, RUN_TASK):
        assert job.task_kwargs["route"] == rerun["route"]
        await app.job_manager.finish_job(job, status=Status.SUCCEEDED, delete_job=True)
    return {key: rerun.get(key) for key in ("action", "route", "status", "delay")}


def rerun_as(action: str, route: str, status: str, delay: int | None) -> dict[str, object]:
    return {"action": action, "route": route, "status": status, "delay": delay}


async def test_a_second_transient_failure_falls_back_past_the_failing_host(
    op_app: RunApp, healer: HealerRuntime, run_env: RunEnvironment
) -> None:
    fail = [await op_failure(op_app, healer, run_env) for _ in range(4)]
    assert fail == [
        rerun_as("retry", "events", "queued", 300),
        rerun_as("try_fallback_route", "event-files", "queued", 600),
        rerun_as("try_fallback_route", "event-files", "queued", 1200),
        rerun_as("try_fallback_route", "event-files", "spent", None),
    ]


@pytest.mark.parametrize("host", [FILES_HOST, None])
async def test_a_transient_failure_no_route_avoids_is_only_retried(
    op_app: RunApp, healer: HealerRuntime, run_env: RunEnvironment, host: str | None
) -> None:
    """The file host, which every route needs, or no single host: today's retries."""
    fail = [await op_failure(op_app, healer, run_env, host=host) for _ in range(4)]
    assert fail == [
        rerun_as("retry", "events", "queued", 300),
        rerun_as("retry", "events", "queued", 600),
        rerun_as("retry", "events", "queued", 1200),
        rerun_as("retry", "events", "spent", None),
    ]


async def test_an_old_window_gets_no_fallback_that_would_cut_it(
    op_app: RunApp, healer: HealerRuntime, run_env: RunEnvironment
) -> None:
    """The last full run is 30 days old: with the 48-hour overlap, the window is longer
    than the 31 days of `event-files`. A later fallback run does not shorten it."""
    source, now = op_app.registry.get("nl_op"), datetime.now(UTC)
    for days, route in ((30, "events"), (2, "event-files")):
        run_id = await stored_run(
            run_env,
            source,
            verdict=RunVerdict.PUBLISHABLE,
            started_at=now - timedelta(days=days),
        )
        async with run_env.session_factory.begin() as session:
            run = await session.get(Run, run_id)
            assert run is not None
            run.stats = {"route": route}
    await op_failure(op_app, healer, run_env)
    second = await op_failure(op_app, healer, run_env)
    assert second == rerun_as("retry", "events", "queued", 600)


async def test_drift_gets_no_fallback_that_would_cut_an_old_window(
    op_app: RunApp, healer: HealerRuntime, run_env: RunEnvironment
) -> None:
    """After drift on `sru` the next route is `event-files`, unless the window is longer
    than its 31 days: the job passes the window on, for drift as for a transient failure."""
    source, now = op_app.registry.get("nl_op"), datetime.now(UTC)

    async def rerun(days: int) -> object:
        await stored_run(
            run_env,
            source,
            verdict=RunVerdict.PUBLISHABLE,
            started_at=now - timedelta(days=days),
        )
        failed = drift(await stored_run(run_env, source), route="sru")
        result = await carry_out_triage(op_app, healer, replace(failed, source_key="nl_op"))
        return result["rerun"]

    assert await rerun(30) == {"action": "try_fallback_route", "status": "no_route_left"}
    recent = await rerun(28)
    assert isinstance(recent, dict)
    assert (recent["route"], recent["status"]) == ("event-files", "queued")


@pytest.mark.parametrize("judged", [RunVerdict.BLOCKED, RunVerdict.QUARANTINED])
async def test_after_a_block_a_transient_failure_stays_on_its_route(
    op_app: RunApp, healer: HealerRuntime, run_env: RunEnvironment, judged: RunVerdict
) -> None:
    """A block is never worked around: with one in the window, no other route is tried.
    It shows as the run's verdict, or as a blocked request of a quarantined run."""
    source, now = op_app.registry.get("nl_op"), datetime.now(UTC)

    async def block(started_at: datetime) -> None:
        run_id = await stored_run(run_env, source, verdict=judged, started_at=started_at)
        async with run_env.session_factory.begin() as session:
            run = await session.get(Run, run_id)
            assert run is not None
            refused = {"blocked": 1} if judged is RunVerdict.QUARANTINED else {}
            run.stats = {"route": "events", "fetch_outcomes": {"ok": 1, **refused}}

    await block(now - timedelta(hours=7))  # before the 6-hour window: no longer counts
    await op_failure(op_app, healer, run_env)
    assert (await op_failure(op_app, healer, run_env))["route"] == "event-files"

    await block(now)
    after = await op_failure(op_app, healer, run_env)
    assert (after["action"], after["route"]) == ("retry", "events")


async def test_a_transient_backfill_is_not_run_again_on_another_route(
    op_app: RunApp, healer: HealerRuntime, run_env: RunEnvironment
) -> None:
    for _ in range(2):
        failed = await op_failure(op_app, healer, run_env, route="sru", kind=RunKind.BACKFILL)
        assert failed["status"] == "backfill"


async def test_an_sru_outage_moves_nl_op_to_the_event_files(
    op_app: RunApp, healer: HealerRuntime, run_env: RunEnvironment
) -> None:
    """The whole path on real runs: SRU answers 500 to the fetch layer, the run records
    the host, health names it, and the second failure's run goes to `event-files`."""

    def answer(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == SRU_HOST:
            return httpx2.Response(500, text="down")
        if request.url.path == "/":
            return httpx2.Response(204)
        return httpx2.Response(301, headers={"Location": f"https://{FILES_HOST}/"})

    decisions: list[TriageDecision] = []

    async def collect(decision: TriageDecision) -> None:
        decisions.append(decision)

    env = replace(run_env, transport=httpx2.MockTransport(answer), clock=ManualClock())
    evaluator = HealthEvaluator(metrics=HealthMetrics(CollectorRegistry()), on_triage=collect)
    routes = []
    for _ in range(2):
        await run_pipeline(
            env, op_app.registry.get("nl_op"), kind=RunKind.SCHEDULED, verdicts=evaluator
        )
        result = await carry_out_triage(op_app, healer, decisions[-1])
        routes.append(result["rerun"]["route"])
        for job in await jobs_of(op_app, RUN_TASK):
            await op_app.job_manager.finish_job(job, status=Status.SUCCEEDED, delete_job=True)
    assert [decision.failing_host for decision in decisions] == [SRU_HOST] * 2
    assert routes == ["events", "event-files"]


async def test_with_the_healer_on_an_open_incident_gets_one_heal_job(
    healer_app: RunApp,
    healer: HealerRuntime,
    run_env: RunEnvironment,
    enabled_toy: RegisteredSource,
) -> None:
    switch_on(healer)
    first = await carry_out_triage(
        healer_app, healer, drift(await stored_run(run_env, enabled_toy))
    )
    second = await carry_out_triage(
        healer_app, healer, drift(await stored_run(run_env, enabled_toy))
    )
    assert (first["heal"], second["heal"]) == ("queued", "already_waiting")
    [heal] = await jobs_of(healer_app, HEAL_TASK)
    assert heal.queue == HEAL_QUEUE
    assert heal.task_kwargs == {"incident": first["incident"]}
    assert heal.queueing_lock == heal_lock("toy_source")
    assert heal.lock is None  # never a run's lock, nor any lock a dead worker could keep
    # The second failure joined the first incident, and its run waits already.
    assert second["incident"] == first["incident"]
    assert second["rerun"]["status"] == "already_waiting"


async def test_an_incident_at_its_attempt_cap_gets_no_heal_job(
    healer_app: RunApp,
    healer: HealerRuntime,
    run_env: RunEnvironment,
    enabled_toy: RegisteredSource,
) -> None:
    # Two sessions spent on the incident: a new failure joins it, but buys no third.
    switch_on(healer)
    assert healer.settings.healer_max_attempts_per_incident == 2
    opened = await healer.tracker.on_triage(drift(await stored_run(run_env, enabled_toy)))
    assert opened is not None
    spent = await healer.tracker.store.save(
        replace(opened, state=IncidentState.UNHEALED, attempts=2), expected=IncidentState.OPEN
    )

    result = await carry_out_triage(
        healer_app, healer, drift(await stored_run(run_env, enabled_toy))
    )

    assert result["incident"] == spent.key
    assert result["state"] == "unhealed"  # the alert stays on
    assert result["heal"] == "attempts_spent"
    assert await jobs_of(healer_app, HEAL_TASK) == []
    # Below the cap it would have been queued.
    await healer.tracker.store.save(replace(spent, attempts=1), expected=IncidentState.UNHEALED)
    again = await carry_out_triage(
        healer_app, healer, drift(await stored_run(run_env, enabled_toy))
    )
    assert again["heal"] == "queued"


async def test_the_fallback_stops_when_no_route_is_left(
    healer_app: RunApp,
    healer: HealerRuntime,
    run_env: RunEnvironment,
    enabled_toy: RegisteredSource,
) -> None:
    result = await carry_out_triage(
        healer_app, healer, drift(await stored_run(run_env, enabled_toy), route="all")
    )
    assert result["rerun"] == {"action": "try_fallback_route", "status": "no_route_left"}
    assert await jobs_of(healer_app, RUN_TASK) == []


async def test_automatic_runs_are_capped_per_source_and_window(
    healer_app: RunApp,
    healer: HealerRuntime,
    run_env: RunEnvironment,
    enabled_toy: RegisteredSource,
) -> None:
    now = datetime.now(UTC)
    # Outside the window, or before the last publishable run: not counted.
    await stored_run(run_env, enabled_toy, started_at=now - timedelta(hours=7))
    await stored_run(run_env, enabled_toy, started_at=now - timedelta(hours=2))
    await stored_run(
        run_env,
        enabled_toy,
        verdict=RunVerdict.PUBLISHABLE,
        reason="ok",
        started_at=now - timedelta(hours=1),
    )
    runs = [
        await stored_run(run_env, enabled_toy, started_at=now - timedelta(minutes=m))
        for m in (30, 20, 10)
    ]
    third = await carry_out_triage(healer_app, healer, transient(runs[-1]))
    assert third["rerun"]["status"] == "queued"
    assert third["rerun"]["delay"] == 1200  # the third failure: 300 s doubled twice
    for job in await jobs_of(healer_app, RUN_TASK):
        await healer_app.job_manager.finish_job(job, status=Status.SUCCEEDED, delete_job=True)

    fourth = await carry_out_triage(
        healer_app, healer, transient(await stored_run(run_env, enabled_toy))
    )
    assert fourth["rerun"]["status"] == "spent"
    assert await jobs_of(healer_app, RUN_TASK) == []


async def test_a_backfill_is_not_run_again(
    healer_app: RunApp,
    healer: HealerRuntime,
    run_env: RunEnvironment,
    enabled_toy: RegisteredSource,
) -> None:
    run_id = await stored_run(run_env, enabled_toy, kind=RunKind.BACKFILL)
    result = await carry_out_triage(healer_app, healer, transient(run_id))
    assert result["rerun"]["status"] == "backfill"
    assert await jobs_of(healer_app, RUN_TASK) == []


async def test_the_heal_job_runs_the_driver_on_an_open_incident(
    healer_app: RunApp,
    healer: HealerRuntime,
    run_env: RunEnvironment,
    enabled_toy: RegisteredSource,
) -> None:
    switch_on(healer)
    await carry_out_triage(healer_app, healer, drift(await stored_run(run_env, enabled_toy)))
    await healer_app.run_worker_async(
        queues=[HEAL_QUEUE], wait=False, install_signal_handlers=False, listen_notify=False
    )
    [heal] = await jobs_of(healer_app, HEAL_TASK)
    assert heal.status == "succeeded"
    incident = await healer.tracker.store.active_for("toy_source")
    assert incident is not None and incident.state is IncidentState.UNHEALED
    assert isinstance(healer.driver(), StubDriver)
    assert healer.driver().healed == [incident.key]  # type: ignore[attr-defined]
    # Done already: a second job for it does nothing.
    switch_on(healer)
    healed_again = await heal_incident(healer, "no-such-incident")
    assert healed_again["status"] == "skipped"


async def test_with_the_healer_off_the_heal_job_builds_nothing(
    healer: HealerRuntime, run_env: RunEnvironment, enabled_toy: RegisteredSource
) -> None:
    def refuse() -> StubDriver:
        pytest.fail("the driver must not be built while the healer is off")

    healer.build_driver = refuse
    assert (await heal_incident(healer, "20261215-abcdef"))["status"] == "healer_off"


async def test_a_heal_job_without_a_bundle_folder_fails_with_the_reason(
    run_env: RunEnvironment, enabled_toy: RegisteredSource, healer: HealerRuntime
) -> None:
    switch_on(healer)
    production = HealerRuntime.from_settings(
        healer.settings,
        sessions=run_env.session_factory,
        blobs=run_env.blobstore,
        registry=Registry([enabled_toy]),
    )
    production.tracker = healer.tracker
    incident = await healer.tracker.on_triage(drift(await stored_run(run_env, enabled_toy)))
    assert incident is not None
    with pytest.raises(SandboxConfigError, match="LAWC_HEALER_BUNDLE_DIR"):
        await heal_incident(production, incident.key)


async def test_a_heal_in_progress_does_not_block_a_run_of_the_source(
    healer_app: RunApp,
    healer: HealerRuntime,
    run_env: RunEnvironment,
    enabled_toy: RegisteredSource,
    toy_api: "ToyApi",
) -> None:
    # A heal session holds neither the run's procrastinate lock nor its advisory lock:
    # while one is in progress, the fallback run of the same source runs to the end.
    healer.settings = Settings(_env_file=None, healer_enabled=True, healer_retry_delay_seconds=0)
    driver = healer.driver()
    assert isinstance(driver, StubDriver)
    driver.gate = asyncio.Event()
    await carry_out_triage(healer_app, healer, drift(await stored_run(run_env, enabled_toy)))
    toy_api.add("A")

    healing = asyncio.create_task(
        healer_app.run_worker_async(
            queues=[HEAL_QUEUE], wait=False, install_signal_handlers=False, listen_notify=False
        )
    )
    try:
        async with asyncio.timeout(10):
            while not driver.healed:
                await asyncio.sleep(0.05)
        await healer_app.run_worker_async(
            queues=[QUEUE], wait=False, install_signal_handlers=False, listen_notify=False
        )
        assert not healing.done()  # the session is still in progress
        [run_job] = await jobs_of(healer_app, RUN_TASK)
        assert run_job.status == "succeeded"
        assert run_job.task_kwargs["route"] == "all"
        async with run_env.session_factory() as session:
            latest = (await session.scalars(select(Run).order_by(Run.id.desc()))).first()
        assert latest is not None and latest.stats["route"] == "all"  # it ran, not "busy"
    finally:
        driver.gate.set()
        await asyncio.wait_for(healing, timeout=10)
    [heal_job] = await jobs_of(healer_app, HEAL_TASK)
    assert heal_job.status == "succeeded"


async def test_the_edges_of_triage_and_heal(
    healer_app: RunApp,
    healer: HealerRuntime,
    run_env: RunEnvironment,
    enabled_toy: RegisteredSource,
    app: RunApp,
) -> None:
    run_id = await stored_run(run_env, enabled_toy)
    # One triage job waits per run.
    assert await defer_triage(healer_app, drift(run_id)) is not None
    assert await defer_triage(healer_app, drift(run_id)) is None
    # A fallback for a source the registry no longer knows queues nothing.
    gone = replace(drift(run_id), source_key="gone_source")
    stored = _StoredRun(RunVerdict.QUARANTINED, None, RunKind.SCHEDULED, None)
    assert (await _automatic_run(healer_app, healer, gone, stored)) == {
        "action": "try_fallback_route",
        "status": "unknown_source",
    }

    # Another worker moved the incident first: the heal job steps aside.
    class Raced(StubDriver):
        async def heal(self, incident: IncidentRecord) -> IncidentRecord:
            msg = f"incident {incident.key} is no longer open"
            raise StaleIncidentError(msg)

    switch_on(healer)
    healer.build_driver = lambda: Raced(healer.tracker)
    incident = await healer.tracker.on_triage(drift(run_id))
    assert incident is not None
    assert (await heal_incident(healer, incident.key))["status"] == "skipped"
    # An app built without a healer runtime cannot run the healer's jobs.
    await defer_triage(app, drift(run_id))
    await app.run_worker_async(
        queues=[TRIAGE_QUEUE], wait=False, install_signal_handlers=False, listen_notify=False
    )
    assert [job.status for job in await jobs_of(app, TRIAGE_TASK)] == ["failed"]


# --- sessions lost with their worker -------------------------------------------------- #


async def investigating_since(
    healer: HealerRuntime, run_env: RunEnvironment, source: RegisteredSource, ago: timedelta
) -> IncidentRecord:
    """The source's incident, `investigating` since `ago` (its session's worker died)."""
    opened = await healer.tracker.on_triage(drift(await stored_run(run_env, source)))
    assert opened is not None
    started = datetime.now(UTC) - ago
    return await healer.tracker.store.save(
        replace(
            opened,
            state=IncidentState.INVESTIGATING,
            attempts=1,
            session_key=f"{opened.key}-1",
            investigating_since=started,
            opened_at=min(opened.opened_at, started),
        ),
        expected=IncidentState.OPEN,
    )


async def test_triage_sweeps_a_lost_session_and_queues_a_heal(
    healer_app: RunApp,
    healer: HealerRuntime,
    run_env: RunEnvironment,
    enabled_toy: RegisteredSource,
) -> None:
    switch_on(healer)
    lost = await investigating_since(healer, run_env, enabled_toy, timedelta(hours=2))

    result = await carry_out_triage(
        healer_app, healer, drift(await stored_run(run_env, enabled_toy))
    )

    assert result["incident"] == lost.key
    assert result["state"] == "unhealed"
    assert result["heal"] == "queued"  # one session spent of two: it is healed again
    stored = await healer.tracker.store.get(lost.key)
    assert stored is not None
    assert stored.detail is not None and stored.detail.startswith("session lost")


async def test_triage_leaves_a_live_session_alone(
    healer_app: RunApp,
    healer: HealerRuntime,
    run_env: RunEnvironment,
    enabled_toy: RegisteredSource,
) -> None:
    switch_on(healer)
    live = await investigating_since(healer, run_env, enabled_toy, timedelta(minutes=5))

    result = await carry_out_triage(
        healer_app, healer, drift(await stored_run(run_env, enabled_toy))
    )

    assert (result["incident"], result["state"], result["heal"]) == (
        live.key,
        "investigating",
        None,
    )


async def test_the_heal_job_sweeps_a_lost_session_then_heals_it(
    healer: HealerRuntime, run_env: RunEnvironment, enabled_toy: RegisteredSource
) -> None:
    switch_on(healer)
    lost = await investigating_since(healer, run_env, enabled_toy, timedelta(hours=2))

    result = await heal_incident(healer, lost.key)

    assert result["status"] == "done"
    assert healer.driver().healed == [lost.key]  # type: ignore[attr-defined]


async def test_a_publishable_run_closes_an_incident_whose_session_was_lost(
    healer_app: RunApp,
    healer: HealerRuntime,
    run_env: RunEnvironment,
    enabled_toy: RegisteredSource,
) -> None:
    lost = await investigating_since(healer, run_env, enabled_toy, timedelta(hours=2))
    ok = replace(
        drift(
            await stored_run(
                run_env, enabled_toy, verdict=RunVerdict.PUBLISHABLE, reason="publishable"
            )
        ),
        verdict=RunVerdict.PUBLISHABLE,
        reason="publishable",
        actions=(),
    )
    result = await carry_out_triage(healer_app, healer, ok)
    assert (result["incident"], result["state"]) == (lost.key, "healed")


# --- end to end: a failing run, its triage, its heal, one pull request ---------------- #

TESTS = Path(__file__).resolve().parents[1]


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_a_failing_run_goes_through_triage_and_heal_to_exactly_one_pr(
    healer_app: RunApp,
    healer: HealerRuntime,
    run_env: RunEnvironment,
    enabled_toy: RegisteredSource,
    tmp_path: Path,
) -> None:
    """W12 acceptance 1, from the start: a quarantined run (drift), the triage job, the
    heal job with a stub agent that proposes a patch, then one PR with the evidence."""
    doubles = _load("lawc_tests_jobs_driver_doubles", TESTS / "healer" / "test_driver.py")
    switch_on(healer)
    github = doubles.FakeGitHub(files=doubles.main_branch_files())
    agent = doubles.StubAgent(edit=doubles.fix_with_fixture)
    raw = await run_env.blobstore.put(doubles.FAILING, content_type="application/json")
    unread = {"native_id": "A", "stage": "parse", "reason": "KeyError: 'articles'"}
    unread["raw_sha256"] = raw.sha256
    async with GitHubApp(
        app_id="123456",
        installation_id="7890123",
        signer=doubles.FakeSigner(),
        repository="example-owner/law-collector",
        transport=github.transport(),
    ) as app:
        healer.build_driver = lambda: HealDriver(
            settings=healer.settings,
            tracker=healer.tracker,
            bundles=BundleBuilder(
                tmp_path / "bundles",
                run_env.blobstore,
                sessions=run_env.session_factory,
                package_root=TESTS.parent / "src" / "lawc",
            ),
            run_session=agent,
            replayer=doubles.InProcessReplayer(),
            sources=Registry([enabled_toy]).get,
            github=app,
            tools=doubles.offline_tools([]),
        )
        reason = "health checks failed: 1 of 1 fetched documents failed to parse (100%, limit 5%)"
        failed = await stored_run(
            run_env, enabled_toy, reason=reason, stats={"failed_documents": [unread]}
        )
        decision = replace(drift(failed), reason=reason, checks=(Check.PARSE_FAILURES,))
        assert await defer_triage(healer_app, decision) is not None

        await healer_app.run_worker_async(
            queues=[TRIAGE_QUEUE], wait=False, install_signal_handlers=False, listen_notify=False
        )
        [triage] = await jobs_of(healer_app, TRIAGE_TASK)
        assert triage.status == "succeeded"
        [heal] = await jobs_of(healer_app, HEAL_TASK)
        assert heal.status == "todo"
        await healer_app.run_worker_async(
            queues=[HEAL_QUEUE], wait=False, install_signal_handlers=False, listen_notify=False
        )

    [heal] = await jobs_of(healer_app, HEAL_TASK)
    assert heal.status == "succeeded"
    incident = await healer.tracker.store.active_for("toy_source")
    assert incident is not None
    assert (incident.state, incident.run_id, incident.attempts) == (
        IncidentState.FIX_PROPOSED,
        failed,
        1,
    )
    assert len(agent.requests) == 1
    (pull,) = github.pulls
    assert pull["head"] == f"heal/toy_source/{incident.key}"
    assert pull["draft"] is False
    assert "The feed renamed `titel` to `title`" in pull["body"]  # the evidence report
    assert "**6 of 6 fixtures pass**" in pull["body"]
    assert (incident.pr_number, incident.branch) == (1, pull["head"])
    assert not [r for r in github.requests if "merge" in r.url.path or r.method == "PUT"]


# --- W18: staged-item retention ------------------------------------------------------ #

NOW = datetime(2026, 12, 15, 3, 0, tzinfo=UTC)


async def _run_with_items(
    run_env: RunEnvironment,
    source_id: int,
    *,
    status: RunStatus,
    verdict: RunVerdict | None,
    days_ago: float | None,
    now: datetime = NOW,
    items: int = 3,
) -> int:
    """A run of the source, finished `days_ago` before `now` (None: still running), with
    `items` staged withdrawals."""
    finished = None if days_ago is None else now - timedelta(days=days_ago)
    started = (finished or now - timedelta(days=30)) - timedelta(minutes=10)
    async with run_env.session_factory.begin() as session:
        run = Run(
            source_id=source_id,
            status=status,
            verdict=verdict,
            started_at=started,
            finished_at=finished,
        )
        session.add(run)
        await session.flush()
        session.add_all(
            StagedItem(
                run_id=run.id,
                kind=StagedItemKind.WITHDRAWAL,
                native_id=f"item-{run.id}-{n}",
                ref={"native_id": f"item-{run.id}-{n}"},
            )
            for n in range(items)
        )
        return run.id


async def _staged_runs(run_env: RunEnvironment) -> dict[int, int]:
    async with run_env.session_factory() as session:
        rows = await session.execute(
            select(StagedItem.run_id, func.count()).group_by(StagedItem.run_id)
        )
        return {run_id: count for run_id, count in rows}


async def _source(run_env: RunEnvironment, key: str) -> int:
    async with run_env.session_factory.begin() as session:
        source = Source(key=key, name=key, jurisdiction="XX")
        session.add(source)
        await session.flush()
        return source.id


async def test_staged_items_of_old_finished_runs_are_deleted_in_batches(
    run_env: RunEnvironment,
) -> None:
    toy = await _source(run_env, "toy_source")
    done, failed, ok = RunStatus.SUCCEEDED, RunStatus.FAILED, RunVerdict.PUBLISHABLE
    old_published = await _run_with_items(run_env, toy, status=done, verdict=ok, days_ago=30)
    old_blocked = await _run_with_items(
        run_env, toy, status=failed, verdict=RunVerdict.BLOCKED, days_ago=30
    )
    never_judged = await _run_with_items(
        run_env, toy, status=RunStatus.CANCELLED, verdict=None, days_ago=30
    )
    kept = {
        # A held run may still be released, from its staged items (pipeline.md §8).
        await _run_with_items(run_env, toy, status=done, verdict=RunVerdict.HELD, days_ago=30),
        # A quarantined run's items may be reprocessed after a parser fix.
        await _run_with_items(
            run_env, toy, status=done, verdict=RunVerdict.QUARANTINED, days_ago=30
        ),
        # Still running (its worker may have died: the next run closes it).
        await _run_with_items(run_env, toy, status=RunStatus.RUNNING, verdict=None, days_ago=None),
        # Inside the retention window.
        await _run_with_items(run_env, toy, status=done, verdict=ok, days_ago=13),
    }
    # Another source's only published run is old, but it is the latest: the healer's
    # last-good evidence (docs/repair-agent.md) for that source.
    other = await _source(run_env, "other_source")
    kept.add(await _run_with_items(run_env, other, status=done, verdict=ok, days_ago=60))

    pruned = await prune_staged_items(
        run_env.session_factory, older_than=timedelta(days=14), now=NOW, batch=2
    )

    assert (pruned.deleted, pruned.remaining) == (9, 0)  # three runs of three, two at a time
    remaining = await _staged_runs(run_env)
    assert set(remaining) == kept
    assert all(count == 3 for count in remaining.values())
    assert not {old_published, old_blocked, never_judged} & set(remaining)
    async with run_env.session_factory() as session:  # the runs themselves stay
        assert await session.scalar(select(func.count()).select_from(Run)) == 8
    # Nothing left to do: a second pass deletes nothing.
    again = await prune_staged_items(
        run_env.session_factory, older_than=timedelta(days=14), now=NOW
    )
    assert (again.deleted, again.remaining) == (0, 0)


async def test_retention_keeps_held_quarantined_running_and_each_sources_latest_published_run(
    run_env: RunEnvironment,
) -> None:
    # Every run here finished long before the retention window: only the keep rules keep
    # them. The source's newest publishable run is old too, and kept as the latest.
    done, ok = RunStatus.SUCCEEDED, RunVerdict.PUBLISHABLE
    toy = await _source(run_env, "toy_source")
    older_published = await _run_with_items(run_env, toy, status=done, verdict=ok, days_ago=40)
    latest_published = await _run_with_items(run_env, toy, status=done, verdict=ok, days_ago=20)
    held = await _run_with_items(run_env, toy, status=done, verdict=RunVerdict.HELD, days_ago=50)
    quarantined = await _run_with_items(
        run_env, toy, status=done, verdict=RunVerdict.QUARANTINED, days_ago=50
    )
    running = await _run_with_items(
        run_env, toy, status=RunStatus.RUNNING, verdict=None, days_ago=None
    )
    other = await _source(run_env, "other_source")
    others_latest = await _run_with_items(run_env, other, status=done, verdict=ok, days_ago=60)

    pruned = await prune_staged_items(
        run_env.session_factory, older_than=timedelta(days=14), now=NOW
    )

    assert pruned.deleted == 3
    assert set(await _staged_runs(run_env)) == {
        latest_published,
        held,
        quarantined,
        running,
        others_latest,
    }
    assert older_published not in await _staged_runs(run_env)


async def test_a_retention_job_stops_at_its_batch_cap_and_logs_what_remains(
    run_env: RunEnvironment, caplog: pytest.LogCaptureFixture
) -> None:
    # A backfill can leave a large backlog; one job must not hold the triage queue while
    # it deletes all of it. It stops after `max_batches`; the next hourly job goes on.
    toy = await _source(run_env, "toy_source")
    done, ok = RunStatus.SUCCEEDED, RunVerdict.PUBLISHABLE
    await _run_with_items(run_env, toy, status=done, verdict=ok, days_ago=30, items=7)
    await _run_with_items(run_env, toy, status=done, verdict=ok, days_ago=1)  # the latest

    with caplog.at_level(logging.INFO, logger="lawc.runs.jobs"):
        first = await prune_staged_items(
            run_env.session_factory,
            older_than=timedelta(days=14),
            now=NOW,
            batch=2,
            max_batches=2,
        )
    assert (first.deleted, first.remaining) == (4, 3)
    [record] = [r for r in caplog.records if r.getMessage().startswith("staged items pruned")]
    assert (record.deleted, record.remaining) == (4, 3)  # type: ignore[attr-defined]

    second = await prune_staged_items(
        run_env.session_factory, older_than=timedelta(days=14), now=NOW, batch=2, max_batches=2
    )
    assert (second.deleted, second.remaining) == (3, 0)


def test_a_retention_job_deletes_at_most_twenty_thousand_items() -> None:
    assert (RETENTION_BATCH, RETENTION_MAX_BATCHES) == (1000, 20)


async def test_retention_is_an_hourly_job_on_the_triage_queue_using_the_setting(
    fresh_database_url: str, run_env: RunEnvironment, enabled_toy: RegisteredSource
) -> None:
    toy = await _source(run_env, "toy_source")
    now, done, ok = datetime.now(UTC), RunStatus.SUCCEEDED, RunVerdict.PUBLISHABLE
    await _run_with_items(run_env, toy, status=done, verdict=ok, days_ago=8, now=now)
    latest = await _run_with_items(run_env, toy, status=done, verdict=ok, days_ago=0, now=now)
    settings = Settings(_env_file=None, worker_staged_item_retention_days=7, healer_text_days=5)
    async with run_env.session_factory.begin() as session:
        for days in (6, 4):  # the texts of the repair agent go in the same job (W69)
            then = now - timedelta(days=days)
            money = dict.fromkeys(("monthly_cap_usd", "session_cap_usd", "reserved_usd"), 5)
            session.add(
                AgentSession(
                    session_key=f"{days} days ago",
                    source_key="toy_source",
                    model="m",
                    month=then.date().replace(day=1),
                    status=AgentSessionStatus.FINISHED,
                    spent_usd=1,
                    started_at=then,
                    finished_at=then,
                    proposal={"diff": "d"},
                    **money,
                )
            )
    app = create_app(
        conninfo=conninfo_from_url(fresh_database_url),
        registry=Registry([enabled_toy]),
        environment=lambda: run_env,
        maintenance=Maintenance(settings=settings, sessions=run_env.session_factory),
    )
    task = app.periodic_registry.periodic_tasks[(RETENTION_TASK, "staged-item-retention")]
    assert task.cron == RETENTION_CRON == "17 * * * *"
    assert task.configure_kwargs["queueing_lock"] == RETENTION_TASK
    assert app.tasks[RETENTION_TASK].queue == TRIAGE_QUEUE
    async with app.open_async():
        await app.tasks[RETENTION_TASK].defer_async(timestamp=1_800_000_000)
        await app.run_worker_async(
            queues=[TRIAGE_QUEUE], wait=False, install_signal_handlers=False, listen_notify=False
        )
        [job] = await jobs_of(app, RETENTION_TASK)
        assert job.status == "succeeded"
    assert set(await _staged_runs(run_env)) == {latest}
    async with run_env.session_factory() as session:
        kept = await session.scalars(
            select(AgentSession.session_key).where(AgentSession.texts_deleted_at.is_(None))
        )
        assert list(kept) == ["4 days ago"]


def test_staged_items_are_kept_three_days_by_default() -> None:
    # The owner's choice on 2026-12-21 (docs/operations.md §10.5): the recovery of a dead
    # publish needs minutes, and every finished backfill window's documents leave Postgres.
    assert Settings(_env_file=None).worker_staged_item_retention_days == 3

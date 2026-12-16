"""A run whose publish died is found and published again (W26).

On 2026-12-16 a hand run of `nl_bwb` was OOM-killed while publishing: its row stayed
`succeeded` with no verdict, and nothing noticed. Publishing is one transaction, so a
dead publish wrote nothing and publishing again is safe.

`run_pipeline` holds the source's run lock (a session advisory lock) from the start of
the run to the end of its publish, and Postgres drops it when the process's connection
ends. The five-minute maintenance job takes a run as dead only when nothing is still at
it: no session holds the source's run lock, and no run job of the source is `doing` with
a live worker (procrastinate's heartbeat). Elapsed time plays no part. It queues
`lawc.publish_run` on the `runs` queue, under the source's job lock; the job takes the
run lock (a live publish makes it do nothing), counts the attempt in `run.stats` and
publishes. After `PUBLISH_RECOVERY_LIMIT` attempts the run is quarantined instead, which
the "run quarantined" alert shows.
"""

import asyncio
import shutil
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from procrastinate.jobs import Job, Status
from prometheus_client import CollectorRegistry
from sqlalchemy import func, select, update

import lawc.pipeline.service as pipeline_service
from lawc.collectors.registry import RegisteredSource, Registry, load_source_package
from lawc.config import Settings
from lawc.db.models import ChangeEvent, Run, RunStatus, RunVerdict, Source
from lawc.db.models.staging import StagedItem
from lawc.health import HealthEvaluator, HealthMetrics
from lawc.pipeline import (
    RunAlreadyJudgedError,
    RunNotFinishedError,
    StagingSink,
    UnknownRunError,
    publish_run,
    run_pipeline,
)
from lawc.pipeline.publish import quarantine_unpublished
from lawc.pipeline.service import PUBLISH_RECOVERIES, PUBLISH_RECOVERY_LIMIT, republish_run
from lawc.runs.jobs import (
    PUBLISH_TASK,
    QUEUE,
    STALLED_TASK,
    TRIAGE_QUEUE,
    DeadPublish,
    Maintenance,
    RunApp,
    conninfo_from_url,
    create_app,
    defer_publish,
    defer_run,
    find_dead_publishes,
    prune_staged_items,
    recover_dead_publishes,
    run_lock,
)
from lawc.runs.locking import source_lock
from lawc.runs.service import RunEnvironment, ensure_source, run_source

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi

STALLED_AFTER = 300.0
RETENTION = timedelta(days=Settings(_env_file=None).worker_staged_item_retention_days)


@pytest.fixture
def enabled_toy(toy: RegisteredSource, tmp_path: Path) -> RegisteredSource:
    target = tmp_path / "toy_source"
    shutil.copytree(toy.path, target, ignore=shutil.ignore_patterns("__pycache__"))
    toml = target / "source.toml"
    toml.write_text(
        toml.read_text(encoding="utf-8").replace("enabled = false", "enabled = true"),
        encoding="utf-8",
    )
    return load_source_package(target)


@pytest.fixture
def metrics() -> HealthMetrics:
    return HealthMetrics(CollectorRegistry())


@pytest.fixture
async def app(
    fresh_database_url: str,
    run_env: RunEnvironment,
    enabled_toy: RegisteredSource,
    metrics: HealthMetrics,
) -> AsyncIterator[RunApp]:
    app = create_app(
        conninfo=conninfo_from_url(fresh_database_url),
        registry=Registry([enabled_toy]),
        environment=lambda: run_env,
        verdicts=HealthEvaluator(metrics=metrics),
        maintenance=Maintenance(
            settings=Settings(_env_file=None), sessions=run_env.session_factory
        ),
    )
    async with app.open_async():
        yield app


async def _dead_run(run_env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi") -> int:
    """A run staged and finished, whose publish never committed: what an OOM kill leaves."""
    for native_id in ("A", "B"):
        toy_api.add(native_id)
    outcome = await run_source(run_env, source, sink=StagingSink(run_env.session_factory))
    assert outcome.status == "succeeded"
    return outcome.run_id


async def _run(run_env: RunEnvironment, run_id: int) -> Run:
    async with run_env.session_factory() as session:
        run = await session.get(Run, run_id)
    assert run is not None
    return run


async def _events(run_env: RunEnvironment) -> int:
    async with run_env.session_factory() as session:
        return len((await session.scalars(select(ChangeEvent.id))).all())


async def _dead(run_env: RunEnvironment) -> list[DeadPublish]:
    """What the sweep finds now, with the default staging retention."""
    return await find_dead_publishes(
        run_env.session_factory, stalled_after=STALLED_AFTER, retention=RETENTION
    )


async def _publish_jobs(app: RunApp) -> list[Job]:
    return [job for job in await app.job_manager.list_jobs_async() if job.task_name == PUBLISH_TASK]


async def _work(app: RunApp, queues: list[str]) -> None:
    await app.run_worker_async(
        queues=queues, wait=False, install_signal_handlers=False, listen_notify=False
    )


# --- the sweep finds a dead publish and publishes it again ---------------------------- #


async def test_the_sweep_publishes_a_run_whose_publish_died(
    app: RunApp, run_env: RunEnvironment, enabled_toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    run_id = await _dead_run(run_env, enabled_toy, toy_api)
    assert (await _run(run_env, run_id)).verdict is None

    await app.tasks[STALLED_TASK].defer_async(timestamp=1_800_000_000)
    await _work(app, [TRIAGE_QUEUE])
    [job] = await _publish_jobs(app)
    assert (job.queue, job.status, job.lock) == (QUEUE, "todo", run_lock("toy_source"))

    await _work(app, [QUEUE])
    run = await _run(run_env, run_id)
    assert run.verdict == RunVerdict.PUBLISHABLE
    assert run.stats[PUBLISH_RECOVERIES] == 1
    assert await _events(run_env) == 2  # A and B added
    # Published: the next sweep finds nothing.
    assert await _dead(run_env) == []


async def test_only_finished_unjudged_runs_with_staged_items_are_dead(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    dead = await _dead_run(run_env, toy, toy_api)
    judged = await _dead_run(run_env, toy, toy_api)
    cancelled = await _dead_run(run_env, toy, toy_api)
    unstaged = (await run_source(run_env, toy)).run_id  # nothing staged (no sink)
    async with run_env.session_factory.begin() as session:
        await session.execute(
            update(Run).where(Run.id == judged).values(verdict=RunVerdict.HELD, verdict_reason="x")
        )
        await session.execute(
            update(Run).where(Run.id == cancelled).values(status=RunStatus.CANCELLED)
        )
    found = await _dead(run_env)
    assert [(item.run_id, item.source_key) for item in found] == [(dead, "toy_source")]
    assert unstaged not in [item.run_id for item in found]


# --- a publish in progress is never taken for dead ------------------------------------ #


async def test_a_publish_holding_the_source_lock_is_not_picked_up(
    app: RunApp, run_env: RunEnvironment, enabled_toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    run_id = await _dead_run(run_env, enabled_toy, toy_api)
    source_id = await ensure_source(run_env, enabled_toy)
    # A live publish (`run_pipeline`, `lawc run`) holds the source's run lock until it ends.
    async with source_lock(run_env.engine, source_id, enabled_toy.key):
        assert await _dead(run_env) == []
        await app.tasks[STALLED_TASK].defer_async(timestamp=1_800_000_000)
        await _work(app, [TRIAGE_QUEUE])
        assert await _publish_jobs(app) == []
    # The lock is gone (its connection ended): now it is dead.
    found = await _dead(run_env)
    assert [item.run_id for item in found] == [run_id]


async def test_a_run_job_with_a_live_worker_hides_the_source_until_its_worker_dies(
    app: RunApp, run_env: RunEnvironment, enabled_toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    run_id = await _dead_run(run_env, enabled_toy, toy_api)
    await defer_run(app, enabled_toy.key)
    worker_id = await app.job_manager.register_worker()
    job = await app.job_manager.fetch_job(queues=None, worker_id=worker_id)  # `doing`, beating
    assert job is not None and job.lock == run_lock(enabled_toy.key)
    assert await _dead(run_env) == []

    await app.connector.execute_query_async(
        "UPDATE procrastinate_workers SET last_heartbeat = now() - interval '1 hour'"
        " WHERE id = %(worker_id)s",
        worker_id=worker_id,
    )
    found = await _dead(run_env)
    assert [item.run_id for item in found] == [run_id]


async def test_run_pipeline_holds_the_source_lock_until_its_publish_ends(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    seen: list[list[int]] = []

    class Probing:
        async def judge(self, review: object) -> pipeline_service.Verdict:
            # Mid-publish, as the sweep would look.
            found = await _dead(run_env)
            seen.append([item.run_id for item in found])
            return pipeline_service.Verdict(RunVerdict.PUBLISHABLE, "ok")

    outcome = await run_pipeline(run_env, toy, verdicts=Probing())
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE
    assert seen == [[]]


# --- the republish refuses to run twice at once ------------------------------------- #


async def test_a_republish_while_the_source_is_locked_does_nothing(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", metrics: HealthMetrics
) -> None:
    run_id = await _dead_run(run_env, toy, toy_api)
    source_id = await ensure_source(run_env, toy)
    async with source_lock(run_env.engine, source_id, toy.key):
        result = await republish_run(
            run_env, toy, run_id, provider=HealthEvaluator(metrics=metrics), retention=RETENTION
        )
    assert (result.status, result.publish) == ("busy", None)
    run = await _run(run_env, run_id)
    assert run.verdict is None
    assert PUBLISH_RECOVERIES not in run.stats  # not counted as an attempt
    assert await _events(run_env) == 0


async def test_a_republish_of_a_judged_run_does_nothing(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", metrics: HealthMetrics
) -> None:
    toy_api.add("A")
    published = await run_pipeline(run_env, toy, verdicts=HealthEvaluator(metrics=metrics))
    provider = HealthEvaluator(metrics=metrics)
    result = await republish_run(
        run_env, toy, published.run.run_id, provider=provider, retention=RETENTION
    )
    assert (result.status, result.publish) == ("not_pending", None)


# --- bounded attempts, then a state the alerts see ----------------------------------- #


class KilledError(Exception):
    """Stands in for the process dying mid-publish: nothing of the transaction commits."""


async def test_a_publish_that_keeps_dying_is_quarantined_after_the_cap(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    metrics: HealthMetrics,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run_id = await _dead_run(run_env, toy, toy_api)
    provider = HealthEvaluator(metrics=metrics)

    async def dies(*args: object, **kwargs: object) -> object:
        raise KilledError

    monkeypatch.setattr(pipeline_service, "publish_run", dies)
    for attempt in range(1, PUBLISH_RECOVERY_LIMIT + 1):
        with pytest.raises(KilledError):
            await republish_run(run_env, toy, run_id, provider=provider, retention=RETENTION)
        run = await _run(run_env, run_id)
        assert (run.verdict, run.stats[PUBLISH_RECOVERIES]) == (None, attempt)

    monkeypatch.setattr(pipeline_service, "publish_run", publish_run)
    result = await republish_run(run_env, toy, run_id, provider=provider, retention=RETENTION)
    assert result.status == "quarantined"
    assert result.publish is not None and not result.publish.published
    run = await _run(run_env, run_id)
    assert run.verdict == RunVerdict.QUARANTINED
    assert run.verdict_reason is not None
    assert f"died {PUBLISH_RECOVERY_LIMIT + 1} times" in run.verdict_reason
    assert run.stats[PUBLISH_RECOVERIES] == PUBLISH_RECOVERY_LIMIT
    assert await _events(run_env) == 0
    async with run_env.session_factory() as session:  # kept, to collect or reprocess
        assert len((await session.scalars(select(StagedItem.id))).all()) == 2
    # The "run quarantined" alert reads this gauge; the counter names the cause.
    sample = metrics.registry.get_sample_value
    labels = {"source": toy.key, "verdict": "quarantined"}
    assert sample("lawc_health_run_verdict", labels) == 1
    assert sample("lawc_health_quarantines_total", {"source": toy.key, "check": "apply"}) == 1
    # Judged now: never found again.
    assert await _dead(run_env) == []


async def test_the_sweep_queues_one_publish_job_per_dead_run(
    app: RunApp, run_env: RunEnvironment, enabled_toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    await _dead_run(run_env, enabled_toy, toy_api)
    for timestamp in (1_800_000_000, 1_800_000_300):
        await app.tasks[STALLED_TASK].defer_async(timestamp=timestamp)
        await _work(app, [TRIAGE_QUEUE])
    jobs = await _publish_jobs(app)
    assert [job.status for job in jobs] == [Status.TODO.value]


async def test_quarantining_refuses_a_run_that_is_not_waiting(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", metrics: HealthMetrics
) -> None:
    provider = HealthEvaluator(metrics=metrics)
    sessions = run_env.session_factory
    with pytest.raises(UnknownRunError):
        await quarantine_unpublished(sessions, 999, reason="x", provider=provider)
    run_id = await _dead_run(run_env, toy, toy_api)
    async with sessions.begin() as session:
        await session.execute(
            update(Run).where(Run.id == run_id).values(status=RunStatus.RUNNING, finished_at=None)
        )
    with pytest.raises(RunNotFinishedError):
        await quarantine_unpublished(sessions, run_id, reason="x", provider=provider)
    async with sessions.begin() as session:
        await session.execute(
            update(Run)
            .where(Run.id == run_id)
            .values(status=RunStatus.SUCCEEDED, finished_at=func.now(), verdict=RunVerdict.HELD)
        )
    with pytest.raises(RunAlreadyJudgedError):
        await quarantine_unpublished(sessions, run_id, reason="x", provider=provider)


async def test_the_sweep_leaves_a_run_of_an_unregistered_source(
    app: RunApp,
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The app's registry knows `toy_source` under another package; rename the row's key.
    run_id = await _dead_run(run_env, toy, toy_api)
    async with run_env.session_factory.begin() as session:
        await session.execute(update(Source).values(key="gone_source"))
    queued = await recover_dead_publishes(
        app, run_env.session_factory, stalled_after=STALLED_AFTER, retention=RETENTION
    )
    assert queued == []
    assert await _publish_jobs(app) == []
    assert any(
        getattr(record, "run_id", None) == run_id and "not registered" in record.getMessage()
        for record in caplog.records
    )


# --- a cancelled republish is not a death (a deploy's SIGTERM) ------------------------ #


@pytest.mark.parametrize("before", [None, 1])
async def test_a_cancelled_republish_takes_its_attempt_back(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    metrics: HealthMetrics,
    monkeypatch: pytest.MonkeyPatch,
    before: int | None,
) -> None:
    run_id = await _dead_run(run_env, toy, toy_api)
    if before is not None:
        async with run_env.session_factory.begin() as session:
            await session.execute(
                update(Run).where(Run.id == run_id).values(stats={PUBLISH_RECOVERIES: before})
            )
    entered = asyncio.Event()

    async def hangs(*args: object, **kwargs: object) -> object:
        entered.set()
        await asyncio.Event().wait()  # a long publish, until the worker's grace runs out
        raise AssertionError("never set")

    monkeypatch.setattr(pipeline_service, "publish_run", hangs)
    task = asyncio.create_task(
        republish_run(
            run_env, toy, run_id, provider=HealthEvaluator(metrics=metrics), retention=RETENTION
        )
    )
    await entered.wait()
    assert (await _run(run_env, run_id)).stats[PUBLISH_RECOVERIES] == (before or 0) + 1
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    run = await _run(run_env, run_id)
    assert run.verdict is None
    assert run.stats.get(PUBLISH_RECOVERIES) == before  # as it was: a deploy is no death
    # The lock went with it: the next sweep finds the run again.
    found = await _dead(run_env)
    assert [item.run_id for item in found] == [run_id]


# --- a run past the staging retention is never published again ------------------------ #


async def _finished_ago(run_env: RunEnvironment, run_id: int, ago: timedelta) -> None:
    async with run_env.session_factory.begin() as session:
        await session.execute(
            update(Run).where(Run.id == run_id).values(finished_at=func.now() - ago)
        )


async def _staged(run_env: RunEnvironment) -> int:
    async with run_env.session_factory() as session:
        return len((await session.scalars(select(StagedItem.id))).all())


async def test_the_sweep_leaves_a_dead_run_past_the_staging_retention(
    app: RunApp, run_env: RunEnvironment, enabled_toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    # The retention job deletes a never-judged run's staged items once it finished more
    # than the retention ago: what is left of them must never be published.
    old = await _dead_run(run_env, enabled_toy, toy_api)
    await _finished_ago(run_env, old, RETENTION + timedelta(minutes=1))
    recent = await _dead_run(run_env, enabled_toy, toy_api)
    await _finished_ago(run_env, recent, RETENTION - timedelta(minutes=1))

    await app.tasks[STALLED_TASK].defer_async(timestamp=1_800_000_000)
    await _work(app, [TRIAGE_QUEUE])
    assert [job.task_kwargs["run_id"] for job in await _publish_jobs(app)] == [recent]


async def test_a_queued_publish_of_a_run_now_past_the_retention_does_nothing(
    app: RunApp, run_env: RunEnvironment, enabled_toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    # Queued inside the retention, run after it (the `runs` queue was busy for a while).
    run_id = await _dead_run(run_env, enabled_toy, toy_api)
    await defer_publish(app, enabled_toy.key, run_id)
    await _finished_ago(run_env, run_id, RETENTION + timedelta(minutes=1))
    await _work(app, [QUEUE])

    run = await _run(run_env, run_id)
    assert run.verdict is None  # left alone, for the retention job
    assert PUBLISH_RECOVERIES not in run.stats
    assert await _events(run_env) == 0
    [job] = await _publish_jobs(app)
    assert job.status == Status.SUCCEEDED.value


async def test_retention_spares_the_staged_items_of_a_source_whose_run_lock_is_held(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    # A republish holds the run lock while it streams the run's rows: the retention job
    # must not delete them under it, whatever the cutoff passes meanwhile.
    run_id = await _dead_run(run_env, toy, toy_api)
    await _finished_ago(run_env, run_id, RETENTION + timedelta(minutes=1))
    source_id = await ensure_source(run_env, toy)
    async with source_lock(run_env.engine, source_id, toy.key):
        pruned = await prune_staged_items(run_env.session_factory, older_than=RETENTION)
        assert (pruned.deleted, await _staged(run_env)) == (0, 2)
    pruned = await prune_staged_items(run_env.session_factory, older_than=RETENTION)
    assert (pruned.deleted, await _staged(run_env)) == (2, 0)

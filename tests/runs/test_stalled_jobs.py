"""Stalled jobs (W18): a job a dead worker left `doing` is retried once, then failed.

procrastinate leaves a job `doing` when its worker dies without finishing it (an OOM
kill, a host reboot, Docker's SIGKILL after the stop grace period). A run job holds its
source's lock `lawc.run:<key>` while `doing`, so before W18 the source never ran
again. `lawc.runs.jobs.recover_stalled_jobs` finds the jobs of workers silent for
`LAWC_WORKER_STALLED_AFTER_SECONDS`; the worker runs it at start and every five minutes.

A worker that stops on a signal (a deploy) is not a dead one: after
`LAWC_WORKER_SHUTDOWN_GRACE_SECONDS` it cuts a run short, closes it `cancelled` and
queues it again as a new job, so a deploy never counts as a stall.
"""

import asyncio
import logging
import shutil
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import date, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from procrastinate.exceptions import AlreadyEnqueued
from procrastinate.jobs import Job, Status
from sqlalchemy import func, select, text

import lawc.runs.jobs as jobs_module
from lawc.collectors.registry import RegisteredSource, Registry, load_source_package
from lawc.config import Settings
from lawc.db.models import ChangeEvent, Expression, Run, RunKind, RunStatus
from lawc.pipeline import run_pipeline
from lawc.pipeline.verdicts import RunReview, Verdict
from lawc.runs.cancel import cancel_run
from lawc.runs.jobs import (
    QUEUE,
    RUN_TASK,
    SCHEDULED_TASK,
    STALLED_CRON,
    STALLED_TASK,
    TRIAGE_QUEUE,
    Maintenance,
    RunApp,
    conninfo_from_url,
    create_app,
    defer_run,
    recover_stalled_jobs,
    run_lock,
)
from lawc.runs.locking import RUN_LOCK_CLASS
from lawc.runs.service import RunEnvironment, ensure_source

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi

STALLED_AFTER = 300.0


@pytest.fixture
def enabled_toy(toy: RegisteredSource, tmp_path: Path) -> RegisteredSource:
    """A copy of the toy source with `enabled = true`, as a scheduled source is."""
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
    app = create_app(
        conninfo=conninfo_from_url(fresh_database_url),
        registry=Registry([enabled_toy]),
        environment=lambda: run_env,
        maintenance=Maintenance(
            settings=Settings(_env_file=None), sessions=run_env.session_factory
        ),
    )
    async with app.open_async():
        yield app


async def _taken_by_a_worker(app: RunApp, *, silent_for: timedelta) -> Job:
    """A worker takes the next job, then sends no heartbeat for `silent_for`."""
    worker_id = await app.job_manager.register_worker()
    job = await app.job_manager.fetch_job(queues=None, worker_id=worker_id)
    assert job is not None and job.id is not None
    await app.connector.execute_query_async(
        "UPDATE procrastinate_workers SET last_heartbeat = now() - %(silent)s"
        " WHERE id = %(worker_id)s",
        silent=silent_for,
        worker_id=worker_id,
    )
    return job


async def _status(app: RunApp, job: Job) -> Status:
    assert job.id is not None
    return await app.job_manager.get_job_status_async(job.id)


async def _runs(run_env: RunEnvironment) -> list[Run]:
    async with run_env.session_factory() as session:
        return list((await session.scalars(select(Run).order_by(Run.id))).all())


async def _run_queued_jobs(app: RunApp, queues: list[str] | None = None) -> None:
    """Run the queued jobs of `queues` (default: `runs` alone) until none is left.

    Not the triage queue by default: the worker's periodic deferrer may queue this
    five-minute tick's stalled-job recovery, which would recover a test's "dead" job
    before the test does.
    """
    await app.run_worker_async(
        queues=queues if queues is not None else [QUEUE],
        wait=False,
        install_signal_handlers=False,
        listen_notify=False,
    )


async def test_a_run_left_doing_by_a_dead_worker_is_retried_and_the_source_runs(
    app: RunApp, run_env: RunEnvironment, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    await defer_run(app, "toy_source", route="all")
    dead = await _taken_by_a_worker(app, silent_for=timedelta(hours=1))
    await _run_queued_jobs(app)
    assert await _runs(run_env) == []  # nothing else to run: the job is the dead worker's

    recovered = await recover_stalled_jobs(app, stalled_after=STALLED_AFTER)

    assert [(job.id, job.task, job.lock, job.status) for job in recovered] == [
        (dead.id, "lawc.run_source", run_lock("toy_source"), Status.TODO)
    ]
    await _run_queued_jobs(app)
    assert [(run.kind, run.status, run.verdict) for run in await _runs(run_env)] == [
        ("manual", "succeeded", "publishable")
    ]
    assert await _status(app, dead) == Status.SUCCEEDED


async def test_the_lock_a_dead_run_holds_is_released_for_the_next_scheduled_run(
    app: RunApp, run_env: RunEnvironment, toy_api: "ToyApi"
) -> None:
    # The plan's case: the next run of the source waits behind the dead job's lock for
    # good. The dead job cannot go back to `todo` (the waiting job holds its queueing
    # lock), so it is failed, and the waiting run then runs.
    toy_api.add("A")
    await defer_run(app, "toy_source", route="all")
    dead = await _taken_by_a_worker(app, silent_for=timedelta(hours=1))
    waiting = await defer_run(app, "toy_source", route="all")
    await _run_queued_jobs(app)
    assert await _runs(run_env) == []  # the lock holds the waiting run back
    assert await app.job_manager.get_job_status_async(waiting) == Status.TODO

    [recovered] = await recover_stalled_jobs(app, stalled_after=STALLED_AFTER)

    assert (recovered.id, recovered.status) == (dead.id, Status.FAILED)
    await _run_queued_jobs(app)
    assert [run.status for run in await _runs(run_env)] == ["succeeded"]
    assert await app.job_manager.get_job_status_async(waiting) == Status.SUCCEEDED


async def test_a_job_that_stalls_again_is_failed(app: RunApp, run_env: RunEnvironment) -> None:
    # A job that kills its worker every time (an OOM) must not loop: one retry only.
    await defer_run(app, "toy_source")
    first = await _taken_by_a_worker(app, silent_for=timedelta(hours=1))
    [retried] = await recover_stalled_jobs(app, stalled_after=STALLED_AFTER)
    assert retried.status == Status.TODO
    again = await _taken_by_a_worker(app, silent_for=timedelta(hours=1))
    assert again.id == first.id and again.attempts == 1

    [failed] = await recover_stalled_jobs(app, stalled_after=STALLED_AFTER)

    assert (failed.id, failed.status) == (first.id, Status.FAILED)
    await _run_queued_jobs(app)
    assert await _runs(run_env) == []


async def test_a_live_workers_job_is_left_alone(app: RunApp) -> None:
    await defer_run(app, "toy_source")
    live = await _taken_by_a_worker(app, silent_for=timedelta(seconds=10))
    assert await recover_stalled_jobs(app, stalled_after=STALLED_AFTER) == []
    assert await _status(app, live) == Status.DOING


async def test_a_job_whose_worker_was_pruned_is_recovered(app: RunApp) -> None:
    # A starting procrastinate worker deletes the rows of workers silent for 30 s; their
    # jobs keep `doing` with no worker. Those are stalled whatever the threshold.
    await defer_run(app, "toy_source")
    dead = await _taken_by_a_worker(app, silent_for=timedelta(seconds=40))
    assert await app.job_manager.prune_stalled_workers(30) != []

    [recovered] = await recover_stalled_jobs(app, stalled_after=3600)

    assert (recovered.id, recovered.status) == (dead.id, Status.TODO)


async def test_a_job_that_moved_on_meanwhile_is_skipped(
    app: RunApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two workers recovering at once, or the dead worker's job finishing late: the job is
    # no longer `doing` when it is retried. It is skipped, not raised.
    await defer_run(app, "toy_source")
    dead = await _taken_by_a_worker(app, silent_for=timedelta(hours=1))
    stalled = list(await app.job_manager.get_stalled_jobs(seconds_since_heartbeat=STALLED_AFTER))
    await app.job_manager.finish_job(dead, status=Status.SUCCEEDED, delete_job=False)

    async def stale_list(**kwargs: object) -> list[Job]:
        return stalled

    monkeypatch.setattr(app.job_manager, "get_stalled_jobs", stale_list)
    assert await recover_stalled_jobs(app, stalled_after=STALLED_AFTER) == []
    assert await _status(app, dead) == Status.SUCCEEDED


async def test_recovery_is_a_periodic_job_on_the_triage_queue(
    app: RunApp, run_env: RunEnvironment, toy_api: "ToyApi"
) -> None:
    periodic = app.periodic_registry.periodic_tasks
    task = periodic[(STALLED_TASK, "stalled-jobs")]
    assert task.cron == STALLED_CRON == "*/5 * * * *"
    assert app.tasks[STALLED_TASK].queue == TRIAGE_QUEUE
    assert task.configure_kwargs["queueing_lock"] == STALLED_TASK

    # The job itself, as the worker runs it.
    toy_api.add("A")
    await defer_run(app, "toy_source", route="all")
    dead = await _taken_by_a_worker(app, silent_for=timedelta(hours=1))
    await app.tasks[STALLED_TASK].defer_async(timestamp=1_800_000_000)
    await _run_queued_jobs(app, queues=[TRIAGE_QUEUE])
    await _run_queued_jobs(app)
    assert await _status(app, dead) == Status.SUCCEEDED
    assert [run.status for run in await _runs(run_env)] == ["succeeded"]


async def test_an_app_without_maintenance_schedules_none_and_refuses_the_job(
    fresh_database_url: str, enabled_toy: RegisteredSource
) -> None:
    app = create_app(
        conninfo=conninfo_from_url(fresh_database_url),
        registry=Registry([enabled_toy]),
        environment=None,
    )
    assert not any(task == STALLED_TASK for task, _ in app.periodic_registry.periodic_tasks)
    async with app.open_async():
        await app.tasks[STALLED_TASK].defer_async(timestamp=1_800_000_000)
        await _run_queued_jobs(app, queues=[TRIAGE_QUEUE])
        assert [job.status for job in await app.job_manager.list_jobs_async()] == ["failed"]


def test_the_threshold_is_well_above_the_heartbeat() -> None:
    # procrastinate's workers beat every 10 s: a live worker is never taken for dead.
    assert Settings(_env_file=None).worker_stalled_after_seconds == 300


# --- a retried run job is safe ----------------------------------------------------------- #


async def _lock_holders(app: RunApp, key: str) -> list[tuple[int, str]]:
    """The jobs that hold or wait on the source's lock: `todo` or `doing`."""
    rows = await app.connector.execute_query_all_async(
        "SELECT id, status FROM procrastinate_jobs"
        " WHERE lock = %(lock)s AND status IN ('todo', 'doing') ORDER BY id",
        lock=run_lock(key),
    )
    return [(row["id"], row["status"]) for row in rows]


async def _published(run_env: RunEnvironment) -> tuple[int, int]:
    """How many expressions and change events are published."""
    async with run_env.session_factory() as session:
        expressions = await session.scalar(select(func.count()).select_from(Expression))
        events = await session.scalar(select(func.count()).select_from(ChangeEvent))
    return expressions or 0, events or 0


async def test_a_retried_run_job_alone_holds_the_sources_lock(
    app: RunApp, run_env: RunEnvironment, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    await defer_run(app, "toy_source", route="all")
    dead = await _taken_by_a_worker(app, silent_for=timedelta(hours=1))

    await recover_stalled_jobs(app, stalled_after=STALLED_AFTER)

    # The same job, back to `todo`: no second job holds or waits on the lock, and no
    # other run of the source can be queued beside it.
    assert await _lock_holders(app, "toy_source") == [(dead.id, "todo")]
    with pytest.raises(AlreadyEnqueued):
        await defer_run(app, "toy_source", route="all")
    await _run_queued_jobs(app)
    assert await _lock_holders(app, "toy_source") == []


async def test_a_retried_run_closes_the_run_its_dead_worker_left_running(
    app: RunApp, run_env: RunEnvironment, enabled_toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    # The dead worker had started a run, staged a document and died (SIGKILL: no
    # `finally` ran), so its run row is still `running`.
    toy_api.add("A")
    source_id = await ensure_source(run_env, enabled_toy)
    async with run_env.session_factory.begin() as session:
        session.add(Run(source_id=source_id, kind=RunKind.MANUAL, status=RunStatus.RUNNING))
    await defer_run(app, "toy_source", route="all")
    await _taken_by_a_worker(app, silent_for=timedelta(hours=1))

    await recover_stalled_jobs(app, stalled_after=STALLED_AFTER)
    await _run_queued_jobs(app)

    [dead_run, rerun] = await _runs(run_env)
    assert (dead_run.status, dead_run.verdict) == ("failed", None)
    assert dead_run.error is not None and dead_run.error.startswith("abandoned")
    assert (rerun.status, rerun.verdict) == ("succeeded", "publishable")
    assert await _published(run_env) == (1, 1)


async def test_a_run_job_retried_after_its_publish_committed_publishes_nothing_twice(
    app: RunApp, run_env: RunEnvironment, enabled_toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    # The worker died after the publish committed and before procrastinate marked the
    # job done: the retry runs the source again over the same window.
    toy_api.add("A")
    await defer_run(app, "toy_source", route="all")
    dead = await _taken_by_a_worker(app, silent_for=timedelta(hours=1))
    await run_pipeline(run_env, enabled_toy, kind=RunKind.MANUAL, route="all")  # its work
    published = await _published(run_env)
    assert published == (1, 1)

    await recover_stalled_jobs(app, stalled_after=STALLED_AFTER)
    await _run_queued_jobs(app)

    assert await _status(app, dead) == Status.SUCCEEDED
    assert [(run.status, run.verdict) for run in await _runs(run_env)] == [
        ("succeeded", "publishable"),
        ("succeeded", "publishable"),
    ]
    assert await _published(run_env) == published  # the same document: nothing new


class _Killed(BaseException):
    """The process dies mid-publish: no `except Exception` sees it."""


class _DiesWhileJudging:
    async def judge(self, review: RunReview) -> Verdict:
        raise _Killed


async def test_a_run_killed_mid_publish_publishes_nothing_and_its_retry_publishes_once(
    app: RunApp, run_env: RunEnvironment, enabled_toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    # The verdict is judged inside the publish transaction, after every document was
    # applied: dying there rolls the whole publish back.
    toy_api.add("A")
    await defer_run(app, "toy_source", route="all")
    await _taken_by_a_worker(app, silent_for=timedelta(hours=1))
    with pytest.raises(_Killed):
        await run_pipeline(
            run_env, enabled_toy, kind=RunKind.MANUAL, route="all", verdicts=_DiesWhileJudging()
        )
    assert await _published(run_env) == (0, 0)
    [unjudged] = await _runs(run_env)
    assert (unjudged.status, unjudged.verdict) == ("succeeded", None)

    await recover_stalled_jobs(app, stalled_after=STALLED_AFTER)
    await _run_queued_jobs(app)

    # The retry starts from the last publishable run (none), so it covers the window the
    # killed publish lost, and publishes the document once.
    assert [(run.status, run.verdict) for run in await _runs(run_env)] == [
        ("succeeded", None),
        ("succeeded", "publishable"),
    ]
    assert await _published(run_env) == (1, 1)


async def test_a_job_running_past_the_threshold_on_a_live_worker_is_never_recovered(
    app: RunApp,
) -> None:
    # The threshold is about heartbeats, not how long a job runs: a run of an hour on a
    # live worker is left alone. Scaled down: a 3-second threshold, a 4-second job, a
    # heartbeat every 0.2 s.
    started, release = asyncio.Event(), asyncio.Event()

    @app.task(name="tests.long_job", queue=QUEUE)
    async def long_job() -> None:
        started.set()
        await release.wait()

    job_id = await app.tasks["tests.long_job"].defer_async()
    worker = asyncio.create_task(
        app.run_worker_async(
            queues=[QUEUE],
            install_signal_handlers=False,
            listen_notify=False,
            update_heartbeat_interval=0.2,
        )
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        for _ in range(4):  # 4 s in all: longer than the threshold
            await asyncio.sleep(1)
            assert await recover_stalled_jobs(app, stalled_after=3.0) == []
        assert await app.job_manager.get_job_status_async(job_id) == Status.DOING
        release.set()
        for _ in range(100):
            if await app.job_manager.get_job_status_async(job_id) == Status.SUCCEEDED:
                break
            await asyncio.sleep(0.05)
        assert await app.job_manager.get_job_status_async(job_id) == Status.SUCCEEDED
    finally:
        release.set()
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


# --- a deploy is not a stall ------------------------------------------------------------- #


async def _jobs(app: RunApp) -> list[dict[str, Any]]:
    rows = await app.connector.execute_query_all_async(
        "SELECT id, task_name, status, attempts, lock, queueing_lock, args"
        " FROM procrastinate_jobs WHERE queue_name = %(queue)s ORDER BY id",
        queue=QUEUE,
    )
    return list(rows)


async def _stop_mid_run(
    app: RunApp,
    toy_api: "ToyApi",
    first: Callable[[], Awaitable[None]] | None = None,
    **options: Any,
) -> None:
    """Start a worker, let it begin a run, do `first`, then stop it as SIGTERM does."""
    worker = asyncio.create_task(
        app.run_worker_async(
            queues=[QUEUE],
            install_signal_handlers=False,
            listen_notify=False,
            shutdown_graceful_timeout=0.2,
            **options,
        )
    )
    await asyncio.wait_for(toy_api.feed_entered.wait(), timeout=10)
    if first is not None:
        await first()
    worker.cancel()  # what `lawc worker` does on SIGTERM: a graceful stop
    await asyncio.gather(worker, return_exceptions=True)


@pytest.mark.parametrize("kind", ["manual", "scheduled"])
async def test_a_run_a_stopping_worker_cuts_short_is_closed_and_queued_again(
    kind: str, app: RunApp, run_env: RunEnvironment, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    toy_api.feed_gate = asyncio.Event()  # the run waits on the feed until the test opens it
    if kind == "manual":
        await defer_run(app, "toy_source", route="all")
        again_args = {"source": "toy_source", "kind": "manual", "route": "all"}
    else:
        await (
            app.tasks[SCHEDULED_TASK]
            .configure(lock=run_lock("toy_source"), task_kwargs={"source": "toy_source"})
            .defer_async(timestamp=1_800_000_000)
        )
        again_args = {"source": "toy_source", "kind": "scheduled"}

    await _stop_mid_run(app, toy_api)

    # The run is closed, not left `running`; its job ends `aborted`; the same run waits as
    # a new job with no attempt counted, so stalled-job recovery has nothing to do.
    assert [(run.kind, run.status) for run in await _runs(run_env)] == [(kind, "cancelled")]
    [cut, again] = await _jobs(app)
    assert cut["status"] == "aborted"  # final; procrastinate counts the attempt it ended
    assert (again["task_name"], again["status"], again["attempts"]) == (RUN_TASK, "todo", 0)
    assert (again["lock"], again["queueing_lock"]) == (run_lock("toy_source"),) * 2
    assert again["args"] == again_args
    assert await recover_stalled_jobs(app, stalled_after=0) == []

    # The next worker runs it.
    toy_api.feed_gate.set()
    await _run_queued_jobs(app)
    assert [(run.status, run.verdict) for run in await _runs(run_env)] == [
        ("cancelled", None),
        ("succeeded", "publishable"),
    ]


async def test_a_stopping_worker_does_not_queue_a_run_again_that_a_person_cancelled(
    app: RunApp, run_env: RunEnvironment, toy_api: "ToyApi"
) -> None:
    """The run lost its lock in a restart of Postgres, a person cancelled it, and then the
    worker stops, as at a deploy."""
    toy_api.add("A")
    toy_api.feed_gate = asyncio.Event()
    await defer_run(app, "toy_source", route="all")
    holder = (
        "FROM pg_locks WHERE locktype = 'advisory' AND classid = CAST(:held AS integer) AND "
        "database = (SELECT oid FROM pg_database WHERE datname = current_database())"
    )
    held = {"held": RUN_LOCK_CLASS}

    async def cancel() -> None:
        await toy_api.feed_entered.wait()
        async with run_env.session_factory() as session:
            await session.execute(text(f"SELECT pg_terminate_backend(pid) {holder}"), held)
            while await session.scalar(text(f"SELECT count(*) {holder}"), held):
                await asyncio.sleep(0.01)
        await cancel_run(run_env.engine, run_env.session_factory, 1, reason="wrong window")

    await _stop_mid_run(app, toy_api, first=cancel)

    [run] = await _runs(run_env)
    assert (run.status, run.verdict) == (RunStatus.CANCELLED, None)
    assert run.stats["cancelled"]["reason"] == "wrong window"
    assert [job["status"] for job in await _jobs(app)] == ["succeeded"]


async def test_a_run_cut_short_while_another_waits_is_covered_by_the_waiting_one(
    app: RunApp, run_env: RunEnvironment, toy_api: "ToyApi", caplog: pytest.LogCaptureFixture
) -> None:
    toy_api.add("A")
    toy_api.feed_gate = asyncio.Event()
    first = await defer_run(app, "toy_source", route="all")
    worker = asyncio.create_task(
        app.run_worker_async(
            queues=[QUEUE],
            install_signal_handlers=False,
            listen_notify=False,
            shutdown_graceful_timeout=0.2,
        )
    )
    await asyncio.wait_for(toy_api.feed_entered.wait(), timeout=10)
    waiting = await defer_run(app, "toy_source", route="all")  # held back by the lock
    with caplog.at_level(logging.WARNING, logger="lawc.runs.jobs"):
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)

    assert [(job["id"], job["status"]) for job in await _jobs(app)] == [
        (first, "aborted"),
        (waiting, "todo"),
    ]
    assert "a run of the source already waits" in caplog.text


async def test_a_run_aborted_on_request_is_not_queued_again(
    app: RunApp, run_env: RunEnvironment, toy_api: "ToyApi"
) -> None:
    # Only a stopping worker queues the run again; an abort someone asked for stands.
    toy_api.add("A")
    toy_api.feed_gate = asyncio.Event()
    job_id = await defer_run(app, "toy_source", route="all")
    worker = asyncio.create_task(
        app.run_worker_async(
            queues=[QUEUE],
            install_signal_handlers=False,
            listen_notify=False,
            abort_job_polling_interval=0.1,
        )
    )
    try:
        await asyncio.wait_for(toy_api.feed_entered.wait(), timeout=10)
        assert await app.job_manager.cancel_job_by_id_async(job_id, abort=True)
        for _ in range(100):
            if await app.job_manager.get_job_status_async(job_id) == Status.ABORTED:
                break
            await asyncio.sleep(0.05)
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
    assert [(job["id"], job["status"]) for job in await _jobs(app)] == [(job_id, "aborted")]
    assert [run.status for run in await _runs(run_env)] == ["cancelled"]


async def test_a_backfill_cut_short_is_queued_again_with_its_window(
    app: RunApp, run_env: RunEnvironment, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    toy_api.feed_gate = asyncio.Event()
    await defer_run(
        app, "toy_source", kind=RunKind.BACKFILL, window=(date(2026, 1, 1), date(2026, 1, 31))
    )

    await _stop_mid_run(app, toy_api)

    [cut, again] = await _jobs(app)
    assert (cut["status"], again["status"]) == ("aborted", "todo")
    assert again["args"] == {
        "source": "toy_source",
        "kind": "backfill",
        "start": "2026-01-01",
        "end": "2026-01-31",
    }


async def test_a_run_cut_short_that_cannot_be_queued_again_says_so(
    app: RunApp,
    run_env: RunEnvironment,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The database went away as the worker stopped: the job still ends, the error is
    # logged, and the source's next run covers the window.
    toy_api.add("A")
    toy_api.feed_gate = asyncio.Event()
    first = await defer_run(app, "toy_source", route="all")

    async def unreachable(*args: object, **kwargs: object) -> int:
        raise ConnectionError("the database went away")

    monkeypatch.setattr(jobs_module, "defer_run", unreachable)
    with caplog.at_level(logging.ERROR, logger="lawc.runs.jobs"):
        await _stop_mid_run(app, toy_api)

    assert [(job["id"], job["status"]) for job in await _jobs(app)] == [(first, "aborted")]
    assert "not queued again: the database went away" in caplog.text

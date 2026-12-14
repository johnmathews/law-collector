"""procrastinate: one periodic job per enabled source, a lock per source, and a worker.

The queue-level half of "two concurrent run jobs for one source cannot both proceed":
run jobs for one source share procrastinate's `lock`, so a second worker cannot take a
job while the first is running one, and a `queueing_lock` keeps at most one waiting.
"""

import shutil
from collections.abc import AsyncIterator
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from procrastinate import exceptions
from procrastinate.jobs import Status
from sqlalchemy import select

from lawc.collectors.registry import RegisteredSource, Registry, load_source_package
from lawc.db.models import ChangeEvent, Run, RunKind, RunVerdict
from lawc.pipeline import Verdict
from lawc.pipeline.verdicts import RunReview
from lawc.runs.jobs import (
    QUEUE,
    RUN_TASK,
    SCHEDULED_TASK,
    RunApp,
    conninfo_from_url,
    create_app,
    defer_run,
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

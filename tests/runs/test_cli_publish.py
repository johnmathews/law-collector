"""`lawc publish <run_id>` (W26): publish by hand a run whose publish died.

A hand run (`lawc run`) killed while publishing leaves its run `succeeded` with no
verdict; without a worker nothing sweeps it. The command publishes it as the
maintenance job would, under the source's run lock, without a cap on attempts.
"""

from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from lawc import cli
from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.registry import RegisteredSource, Registry
from lawc.config import Settings, get_settings
from lawc.db.models import Run, RunVerdict
from lawc.db.session import create_session_factory
from lawc.pipeline import StagingSink
from lawc.pipeline.service import PUBLISH_RECOVERIES
from lawc.runs.locking import source_lock
from lawc.runs.service import RunEnvironment, ensure_source, run_source

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi


@pytest.fixture
def toy_registry(toy: RegisteredSource, monkeypatch: pytest.MonkeyPatch) -> Registry:
    registry = Registry([toy])
    monkeypatch.setattr(cli, "load_registry", lambda: registry)
    return registry


@pytest.fixture
def cli_database(fresh_database_url: str) -> Iterator[str]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("LAWC_DATABASE_URL", fresh_database_url)
        get_settings.cache_clear()
        yield fresh_database_url
    get_settings.cache_clear()


@pytest.fixture
async def cli_env(
    cli_database: str, toy_api: "ToyApi", monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[RunEnvironment]:
    engine = create_async_engine(cli_database, poolclass=NullPool)
    env = RunEnvironment(
        engine=engine,
        session_factory=create_session_factory(engine),
        blobstore=InMemoryBlobStore(),
        transport=toy_api.transport(),
    )

    def open_environment(settings: Settings) -> RunEnvironment:
        return env

    monkeypatch.setattr(cli, "open_environment", open_environment)
    try:
        yield env
    finally:
        await engine.dispose()


async def _dead_run(env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi") -> int:
    toy_api.add("A")
    outcome = await run_source(env, toy, sink=StagingSink(env.session_factory))
    return outcome.run_id


async def _run(env: RunEnvironment, run_id: int) -> Run:
    async with env.session_factory() as session:
        run = await session.get(Run, run_id)
    assert run is not None
    return run


async def test_publish_publishes_a_run_whose_publish_died(
    cli_env: RunEnvironment,
    toy_registry: Registry,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = await _dead_run(cli_env, toy, toy_api)
    assert await cli.main_async(["publish", str(run_id)]) == cli.EXIT_OK
    assert '"status": "published"' in capsys.readouterr().out
    run = await _run(cli_env, run_id)
    assert run.verdict is not None
    assert run.stats[PUBLISH_RECOVERIES] == 1


async def test_publish_refuses_a_judged_or_unknown_run(
    cli_env: RunEnvironment,
    toy_registry: Registry,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert await cli.main_async(["publish", "999"]) == cli.EXIT_USAGE
    assert "there is no run with id 999" in capsys.readouterr().err

    run_id = await _dead_run(cli_env, toy, toy_api)
    assert await cli.main_async(["publish", str(run_id)]) == cli.EXIT_OK
    capsys.readouterr()
    assert await cli.main_async(["publish", str(run_id)]) == cli.EXIT_USAGE
    assert "not waiting for a publish" in capsys.readouterr().err
    assert (await _run(cli_env, run_id)).verdict == RunVerdict.PUBLISHABLE


async def test_publish_does_nothing_while_the_source_is_busy(
    cli_env: RunEnvironment,
    toy_registry: Registry,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = await _dead_run(cli_env, toy, toy_api)
    source_id = await ensure_source(cli_env, toy)
    async with source_lock(cli_env.engine, source_id, toy.key):
        assert await cli.main_async(["publish", str(run_id)]) == cli.EXIT_BUSY
    assert "holds its lock" in capsys.readouterr().err
    run = await _run(cli_env, run_id)
    assert run.verdict is None and PUBLISH_RECOVERIES not in run.stats


async def test_publish_refuses_a_run_of_an_unregistered_source(
    cli_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = await _dead_run(cli_env, toy, toy_api)
    monkeypatch.setattr(cli, "load_registry", lambda: Registry([]))
    assert await cli.main_async(["publish", str(run_id)]) == cli.EXIT_USAGE
    assert "toy_source" in capsys.readouterr().err
    assert (await _run(cli_env, run_id)).verdict is None


async def test_publish_refuses_a_run_past_the_staging_retention(
    cli_env: RunEnvironment,
    toy_registry: Registry,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = await _dead_run(cli_env, toy, toy_api)
    days = Settings(_env_file=None).worker_staged_item_retention_days
    async with cli_env.session_factory.begin() as session:
        await session.execute(
            update(Run)
            .where(Run.id == run_id)
            .values(finished_at=func.now() - timedelta(days=days, minutes=1))
        )
    assert await cli.main_async(["publish", str(run_id)]) == cli.EXIT_USAGE
    refusal = capsys.readouterr().err
    assert "staging retention" in refusal
    assert "`lawc backfill` with the same window or works" in refusal
    run = await _run(cli_env, run_id)
    assert run.verdict is None and PUBLISH_RECOVERIES not in run.stats

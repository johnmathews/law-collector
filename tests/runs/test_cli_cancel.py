"""`lawc runs cancel <run_id>` (W34): end a run stopped by hand, so nothing publishes it.

`docker stop` on a backfill's one-off container leaves its run `succeeded` with no
verdict and with staged items: exactly what the W26 dead-publish sweep re-queues for
publishing. Cancelling the run under the source's run lock marks it `cancelled`, which
the sweep (and `lawc publish`) never touch. While the lock is held (the run, or its
publish, is still going) the command refuses and changes nothing.
"""

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from lawc import cli
from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.registry import RegisteredSource, Registry
from lawc.config import Settings, get_settings
from lawc.db.models import Run, RunStatus, RunVerdict
from lawc.db.session import create_session_factory
from lawc.pipeline import StagingSink
from lawc.runs.cancel import (
    CancelRefusedError,
    RunCancelledError,
    UnknownRunError,
    cancel_run,
)
from lawc.runs.jobs import find_dead_publishes
from lawc.runs.locking import SourceBusyError, source_lock
from lawc.runs.service import RunEnvironment, ensure_source, run_source

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi

STALLED_AFTER = 300.0
RETENTION = timedelta(days=14)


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


async def _stopped_run(env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi") -> int:
    """A run that staged its items and was stopped before its publish: no verdict."""
    toy_api.add("A")
    outcome = await run_source(env, toy, sink=StagingSink(env.session_factory))
    return outcome.run_id


async def _run(env: RunEnvironment, run_id: int) -> Run:
    async with env.session_factory() as session:
        run = await session.get(Run, run_id)
    assert run is not None
    return run


async def _swept(env: RunEnvironment) -> list[int]:
    found = await find_dead_publishes(
        env.session_factory, stalled_after=STALLED_AFTER, retention=RETENTION
    )
    return [dead.run_id for dead in found]


async def test_cancel_marks_the_run_cancelled_and_the_sweep_skips_it(
    cli_env: RunEnvironment,
    toy_registry: Registry,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = await _stopped_run(cli_env, toy, toy_api)
    assert await _swept(cli_env) == [run_id]  # what the W26 sweep would publish

    before = datetime.now(UTC)
    code = await cli.main_async(["runs", "cancel", str(run_id), "--reason", "stopped by hand"])

    assert code == cli.EXIT_OK
    assert '"status": "cancelled"' in capsys.readouterr().out
    run = await _run(cli_env, run_id)
    assert run.status is RunStatus.CANCELLED
    assert run.verdict is None
    cancelled = run.stats["cancelled"]
    assert (cancelled["by"], cancelled["reason"]) == ("operator", "stopped by hand")
    assert datetime.fromisoformat(cancelled["at"]) >= before
    assert run.stats["route"] == "changes"  # the run's own stats are kept
    assert run.finished_at is not None
    assert await _swept(cli_env) == []


async def test_cancel_refuses_while_the_lock_is_held_and_changes_nothing(
    cli_env: RunEnvironment,
    toy_registry: Registry,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = await _stopped_run(cli_env, toy, toy_api)
    source_id = await ensure_source(cli_env, toy)
    async with source_lock(cli_env.engine, source_id, toy.key):
        assert await cli.main_async(["runs", "cancel", str(run_id)]) == 1
    assert "holds its lock" in capsys.readouterr().err
    run = await _run(cli_env, run_id)
    assert run.status is RunStatus.SUCCEEDED
    assert "cancelled" not in run.stats
    assert await _swept(cli_env) == [run_id]


async def test_cancel_of_an_unknown_run_exits_2(
    cli_env: RunEnvironment, toy_registry: Registry, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await cli.main_async(["runs", "cancel", "999"]) == 2
    assert "there is no run with id 999" in capsys.readouterr().err


async def test_cancel_refuses_a_judged_run(
    cli_env: RunEnvironment,
    toy_registry: Registry,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = await _stopped_run(cli_env, toy, toy_api)
    async with cli_env.session_factory.begin() as session:
        await session.execute(
            update(Run).where(Run.id == run_id).values(verdict=RunVerdict.HELD, verdict_reason="x")
        )
    assert await cli.main_async(["runs", "cancel", str(run_id)]) == cli.EXIT_USAGE
    assert "already judged (held)" in capsys.readouterr().err
    assert (await _run(cli_env, run_id)).status is RunStatus.SUCCEEDED


async def test_cancelling_twice_keeps_the_first_record(
    cli_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    run_id = await _stopped_run(cli_env, toy, toy_api)
    first = await cancel_run(cli_env.engine, cli_env.session_factory, run_id, reason="one")
    again = await cancel_run(cli_env.engine, cli_env.session_factory, run_id, reason="two")
    assert first.changed and not again.changed
    assert (await _run(cli_env, run_id)).stats["cancelled"]["reason"] == "one"
    assert again.summary()["status"] == "cancelled"


async def test_cancel_run_raises_for_the_cli_to_map(
    cli_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    with pytest.raises(UnknownRunError):
        await cancel_run(cli_env.engine, cli_env.session_factory, 999)
    run_id = await _stopped_run(cli_env, toy, toy_api)
    source_id = await ensure_source(cli_env, toy)
    async with source_lock(cli_env.engine, source_id, toy.key):
        with pytest.raises(SourceBusyError):
            await cancel_run(cli_env.engine, cli_env.session_factory, run_id)
    async with cli_env.session_factory.begin() as session:
        await session.execute(
            update(Run).where(Run.id == run_id).values(verdict=RunVerdict.PUBLISHABLE)
        )
    with pytest.raises(CancelRefusedError):
        await cancel_run(cli_env.engine, cli_env.session_factory, run_id)


async def test_an_abandoned_running_run_can_be_cancelled(
    cli_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    run_id = await _stopped_run(cli_env, toy, toy_api)
    async with cli_env.session_factory.begin() as session:
        await session.execute(
            update(Run).where(Run.id == run_id).values(status=RunStatus.RUNNING, finished_at=None)
        )
    outcome = await cancel_run(cli_env.engine, cli_env.session_factory, run_id)
    run = await _run(cli_env, run_id)
    assert outcome.changed and run.status is RunStatus.CANCELLED
    assert run.finished_at is not None
    assert run.stats["cancelled"]["reason"] is None


async def test_a_run_command_whose_run_was_cancelled_by_hand_says_so(
    cli_env: RunEnvironment,
    toy_registry: Registry,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    async def cancelled(*args: object, **options: object) -> None:
        raise RunCancelledError(7)

    monkeypatch.setattr(cli, "run_pipeline", cancelled)
    assert await cli.main_async(["run", "toy_source"]) == cli.EXIT_FAILED
    assert "run 7 was cancelled by hand" in capsys.readouterr().err


async def test_cancel_without_a_database_says_what_to_do(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Postgres restarts just then. A commit whose answer was lost may have been stored."""
    monkeypatch.setenv("LAWC_DATABASE_URL", "postgresql+psycopg://u:hidden@127.0.0.1:1/none")
    get_settings.cache_clear()
    try:
        assert await cli.main_async(["runs", "cancel", "7", "--reason", "x"]) == cli.EXIT_FAILED
    finally:
        monkeypatch.undo()
        get_settings.cache_clear()
    out, err = capsys.readouterr()
    assert out == ""
    assert "no answer from the database" in err
    assert "run the command again" in err
    assert "hidden" not in err
    assert "Traceback" not in err

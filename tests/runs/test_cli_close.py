"""`lawc runs close <run_id> --reason TEXT`: nobody needs the run's work. Nothing else changes."""

from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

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
from lawc.pipeline.publish import release_run
from lawc.runs.cancel import UnknownRunError, cancel_run
from lawc.runs.close import CloseRefusedError, close_run
from lawc.runs.locking import source_lock
from lawc.runs.service import RunEnvironment, ensure_source, run_source

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi

WHY = ["--reason", "a trial"]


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


async def _set(env: RunEnvironment, run_id: int, **values: Any) -> None:
    async with env.session_factory.begin() as session:
        await session.execute(update(Run).where(Run.id == run_id).values(**values))


def _row(run: Run) -> dict[str, Any]:
    return {column.key: getattr(run, column.key) for column in Run.__table__.columns}


@pytest.mark.parametrize(
    ("status", "verdict"),
    [
        (RunStatus.SUCCEEDED, RunVerdict.HELD),
        (RunStatus.SUCCEEDED, RunVerdict.QUARANTINED),
        (RunStatus.FAILED, RunVerdict.BLOCKED),
        (RunStatus.FAILED, None),
    ],
)
async def test_closing_writes_who_and_why_and_changes_nothing_else(
    status: RunStatus,
    verdict: RunVerdict | None,
    cli_env: RunEnvironment,
    toy_registry: Registry,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = await _stopped_run(cli_env, toy, toy_api)
    await _set(cli_env, run_id, status=status, verdict=verdict, verdict_reason="x")
    before = _row(await _run(cli_env, run_id))
    began = datetime.now(UTC)
    assert await cli.main_async(["runs", "close", str(run_id), *WHY]) == cli.EXIT_OK
    said = capsys.readouterr()
    assert '"changed": true' in said.out
    alert = "A phone alert about this run goes on until a later run of toy_source is judged."
    assert (alert in said.err) is (verdict is not None)
    after = _row(await _run(cli_env, run_id))
    record = after["stats"].pop("closed")
    assert after == before
    assert (record["by"], record["reason"]) == ("operator", "a trial")
    assert datetime.fromisoformat(record["at"]) >= began
    # A second time keeps the first record.
    again = await close_run(cli_env.engine, cli_env.session_factory, run_id, reason="other")
    assert not again.changed and again.record == record


async def test_a_held_run_that_was_closed_can_still_be_released(
    cli_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    run_id = await _stopped_run(cli_env, toy, toy_api)
    await _set(cli_env, run_id, verdict=RunVerdict.HELD, verdict_reason="x")
    await close_run(cli_env.engine, cli_env.session_factory, run_id, reason="a trial")
    outcome = await release_run(cli_env.session_factory, run_id)
    assert outcome.verdict is RunVerdict.PUBLISHABLE
    with pytest.raises(CloseRefusedError, match="it is published"):
        await close_run(cli_env.engine, cli_env.session_factory, run_id, reason="a trial")


async def test_closing_is_refused_while_the_source_is_at_work(
    cli_env: RunEnvironment,
    toy_registry: Registry,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = await _stopped_run(cli_env, toy, toy_api)
    await _set(cli_env, run_id, verdict=RunVerdict.HELD)
    source_id = await ensure_source(cli_env, toy)
    async with source_lock(cli_env.engine, source_id, toy.key):
        assert await cli.main_async(["runs", "close", str(run_id), *WHY]) == cli.EXIT_FAILED
    assert "close it when that has ended" in capsys.readouterr().err
    assert "closed" not in (await _run(cli_env, run_id)).stats


@pytest.mark.parametrize("status", [RunStatus.RUNNING, RunStatus.SUCCEEDED])
async def test_a_run_that_could_still_be_published_is_one_to_cancel(
    status: RunStatus,
    cli_env: RunEnvironment,
    toy_registry: Registry,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    capsys: pytest.CaptureFixture[str],
) -> None:
    run_id = await _stopped_run(cli_env, toy, toy_api)
    ended: dict[str, Any] = {"finished_at": None} if status is RunStatus.RUNNING else {}
    await _set(cli_env, run_id, status=status, **ended)
    assert await cli.main_async(["runs", "close", str(run_id), *WHY]) == cli.EXIT_USAGE
    assert f"`lawc runs cancel {run_id}` ends it" in capsys.readouterr().err
    assert "closed" not in (await _run(cli_env, run_id)).stats
    # And that command takes it.
    assert (await cancel_run(cli_env.engine, cli_env.session_factory, run_id)).changed


async def test_closing_needs_a_known_run_and_a_reason(
    cli_env: RunEnvironment, toy_registry: Registry, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await cli.main_async(["runs", "close", "999", *WHY]) == cli.EXIT_USAGE
    assert "there is no run with id 999" in capsys.readouterr().err
    with pytest.raises(UnknownRunError):
        await close_run(cli_env.engine, cli_env.session_factory, 999, reason="x")
    for reason in ([], ["--reason", ""], ["--reason", "  "]):
        with pytest.raises(SystemExit) as refused:
            await cli.main_async(["runs", "close", "1", *reason])
        assert refused.value.code == cli.EXIT_USAGE

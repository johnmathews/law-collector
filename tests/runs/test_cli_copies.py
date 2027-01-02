"""The commands for a source that only keeps daily copies (docs/collectors.md §6.6 to §8)."""

import json
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from lawc import cli
from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.registry import RegisteredSource, Registry
from lawc.config import Settings, get_settings
from lawc.db.models import Expression, Run
from lawc.db.session import create_session_factory
from lawc.fetch.clock import ManualClock
from lawc.runs.locking import source_lock
from lawc.runs.service import RunEnvironment, ensure_source

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi

Out = pytest.CaptureFixture[str]


@pytest.fixture
def source(toy: RegisteredSource) -> RegisteredSource:
    changes = {"collect_only": True, "read_copies": True}
    return replace(toy, config=toy.config.model_copy(update=changes))


@pytest.fixture(autouse=True)
def registry(source: RegisteredSource, monkeypatch: pytest.MonkeyPatch) -> Registry:
    registry = Registry([source])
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
async def env(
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


async def _count(env: RunEnvironment, model: Any) -> int:
    async with env.session_factory() as session:
        return await session.scalar(select(func.count()).select_from(model)) or 0


async def _yesterday(env: RunEnvironment) -> None:
    """Move every run to the day before."""
    async with env.session_factory.begin() as session:
        ago = {"ago": timedelta(days=1)}
        await session.execute(
            text("UPDATE run SET started_at = started_at - :ago, finished_at = finished_at - :ago"),
            ago,
        )


async def test_run_keeps_its_place_however_long_the_copy_takes(
    env: RunEnvironment, toy_api: "ToyApi", monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the worker makes a copy take turns: nothing would queue the next one here."""
    for name in "ABCDEF":
        toy_api.add(name)
    clock = ManualClock()

    async def slow(request: httpx2.Request) -> httpx2.Response:
        clock.now += 40 * 60
        return await toy_api.handle(request)

    slowly = replace(env, clock=clock, transport=httpx2.MockTransport(slow))
    monkeypatch.setattr(cli, "open_environment", lambda settings: slowly)
    assert await cli.main_async(["run", "toy_source"]) == cli.EXIT_OK


async def test_run_says_whether_the_copy_is_complete(
    env: RunEnvironment, toy_api: "ToyApi", capsys: Out
) -> None:
    toy_api.add("A")
    toy_api.statuses["A"] = 400
    assert await cli.main_async(["run", "toy_source"]) == cli.EXIT_FAILED
    captured = capsys.readouterr()
    shown = json.loads(captured.out)
    assert shown["copies"]["complete"] is False
    assert f"the copy of run {shown['run_id']} is not complete" in captured.err
    assert "1 request got no answer" in captured.err
    assert "lawc run toy_source" in captured.err

    toy_api.statuses.clear()
    assert await cli.main_async(["run", "toy_source"]) == cli.EXIT_OK
    shown = json.loads(capsys.readouterr().out)
    assert shown["copies"]["complete"] is True
    assert "verdict" not in shown


async def test_run_goes_on_from_a_run_that_a_person_names(
    env: RunEnvironment, toy_api: "ToyApi", capsys: Out
) -> None:
    for name in "AB":
        toy_api.add(name)
    toy_api.statuses["B"] = 400
    assert await cli.main_async(["run", "toy_source"]) == cli.EXIT_FAILED
    first = json.loads(capsys.readouterr().out)["run_id"]
    await _yesterday(env)
    toy_api.statuses.clear()
    command = ["run", "toy_source", "--reuse-run"]
    assert await cli.main_async([*command, "999"]) == cli.EXIT_USAGE
    assert "there is no run 999" in capsys.readouterr().err
    assert await cli.main_async([*command, str(first), "--defer"]) == cli.EXIT_USAGE
    assert "--defer" in capsys.readouterr().err
    assert await cli.main_async([*command, str(first)]) == cli.EXIT_OK
    copies = json.loads(capsys.readouterr().out)["copies"]
    assert (copies["goes_on_from"], copies["taken_over"]) == ([first], 1)


async def test_a_source_that_publishes_goes_on_from_no_run(
    env: RunEnvironment, toy: RegisteredSource, monkeypatch: pytest.MonkeyPatch, capsys: Out
) -> None:
    monkeypatch.setattr(cli, "load_registry", lambda: Registry([toy]))
    assert await cli.main_async(["run", "toy_source", "--reuse-run", "1"]) == cli.EXIT_USAGE
    assert "only for a source that only keeps copies" in capsys.readouterr().err
    assert await _count(env, Run) == 0


@pytest.mark.parametrize("more", [[], ["--defer"]])
async def test_a_backfill_is_refused_before_anything_is_written(
    env: RunEnvironment, more: list[str], capsys: Out
) -> None:
    window = ["--from", "2026-01-01", "--to", "2026-01-02"]
    assert await cli.main_async(["backfill", "toy_source", *window, *more]) == cli.EXIT_USAGE
    assert "toy_source only keeps daily copies" in capsys.readouterr().err
    assert await _count(env, Run) == 0
    async with env.session_factory() as session:
        queued = await session.scalar(text("SELECT count(*) FROM procrastinate_jobs"))
    assert queued == 0


async def test_run_can_be_queued_for_the_worker(env: RunEnvironment, capsys: Out) -> None:
    assert await cli.main_async(["run", "toy_source", "--defer"]) == cli.EXIT_OK
    assert "queued manual run of toy_source" in capsys.readouterr().out


async def test_read_copies_reads_the_oldest_and_says_what_is_left(
    env: RunEnvironment, source: RegisteredSource, toy_api: "ToyApi", capsys: Out
) -> None:
    assert await cli.main_async(["read-copies", "toy_source"]) == cli.EXIT_USAGE
    assert "toy_source has no copy to read" in capsys.readouterr().err
    toy_api.add("A")
    assert await cli.main_async(["run", "toy_source"]) == cli.EXIT_OK
    await _yesterday(env)
    assert await cli.main_async(["run", "toy_source"]) == cli.EXIT_OK
    capsys.readouterr()

    source_id = await ensure_source(env, source)
    async with source_lock(env.engine, source_id, source.key):
        assert await cli.main_async(["read-copies", "toy_source"]) == cli.EXIT_BUSY
    capsys.readouterr()

    assert await cli.main_async(["read-copies", "toy_source"]) == cli.EXIT_OK
    shown = json.loads(capsys.readouterr().out)
    assert (shown["verdict"], shown["left"], shown["read_copies"]["run"]) == ("publishable", 1, 1)
    assert await _count(env, Expression) == 1
    day = shown["read_copies"]["day"]
    assert await cli.main_async(["read-copies", "toy_source", "--day", day]) == cli.EXIT_USAGE
    assert f"of {day} is read already" in capsys.readouterr().err
    assert await cli.main_async(["read-copies", "nope"]) == cli.EXIT_USAGE


async def test_read_copies_says_what_to_set_first(
    env: RunEnvironment, toy: RegisteredSource, monkeypatch: pytest.MonkeyPatch, capsys: Out
) -> None:
    hidden = replace(toy, config=toy.config.model_copy(update={"collect_only": True}))
    monkeypatch.setattr(cli, "load_registry", lambda: Registry([hidden]))
    assert await cli.main_async(["read-copies", "toy_source"]) == cli.EXIT_USAGE
    assert "Set read_copies = true" in capsys.readouterr().err
    assert await _count(env, Run) == 0


async def test_a_held_reading_says_how_to_go_on(
    env: RunEnvironment, toy_api: "ToyApi", capsys: Out
) -> None:
    for name in "AB":
        toy_api.add(name)
    assert await cli.main_async(["run", "toy_source"]) == cli.EXIT_OK
    await _yesterday(env)
    toy_api.items.clear()
    for name in "AB":
        toy_api.withdraw(name)
    assert await cli.main_async(["run", "toy_source"]) == cli.EXIT_OK
    assert await cli.main_async(["read-copies", "toy_source"]) == cli.EXIT_OK
    capsys.readouterr()
    assert await cli.main_async(["read-copies", "toy_source"]) == cli.EXIT_OK
    assert "`lawc release 4`" in capsys.readouterr().err
    assert await cli.main_async(["read-copies", "toy_source"]) == cli.EXIT_USAGE
    assert "`lawc release 4`" in capsys.readouterr().err

    assert await cli.main_async(["run", "toy_source"]) == cli.EXIT_OK  # one more day to read
    assert await cli.main_async(["runs", "close", "4", "--reason", "x"]) == cli.EXIT_OK
    capsys.readouterr()
    assert await cli.main_async(["read-copies", "toy_source"]) == cli.EXIT_OK
    shown = json.loads(capsys.readouterr().out)
    assert shown["read_copies"]["run"] == 5
    assert [copy["run"] for copy in shown["given_up"]] == [2]


async def test_a_quarantined_reading_says_how_to_go_on(
    env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
    capsys: Out,
) -> None:
    """A copy of a bad day can be one: without the way out, it stands before all later ones."""
    toy_api.add("A")
    assert await cli.main_async(["run", "toy_source"]) == cli.EXIT_OK
    capsys.readouterr()

    def broken(self: object, raw: Any) -> None:
        msg = "the reader is not right yet"
        raise ValueError(msg)

    monkeypatch.setattr(source.collector_class, "parse", broken)
    assert await cli.main_async(["read-copies", "toy_source"]) == cli.EXIT_FAILED
    *_, hint, reason = capsys.readouterr().err.splitlines()
    assert "`lawc runs close 2 --reason TEXT` leaves it out" in hint
    assert "run 2 of toy_source is quarantined" in reason


async def test_publish_says_that_a_copy_is_not_to_be_published(
    env: RunEnvironment, capsys: Out
) -> None:
    assert await cli.main_async(["run", "toy_source"]) == cli.EXIT_OK
    capsys.readouterr()
    assert await cli.main_async(["publish", "1"]) == cli.EXIT_USAGE
    said = capsys.readouterr().err
    assert "kept daily copies" in said
    assert "lawc read-copies toy_source" in said


async def test_sources_shows_the_mode(toy: RegisteredSource, capsys: Out) -> None:
    assert await cli.main_async(["sources"]) == cli.EXIT_OK
    assert "only keeps copies" in capsys.readouterr().out


async def test_sources_says_nothing_of_it_for_a_source_that_publishes(
    toy: RegisteredSource, monkeypatch: pytest.MonkeyPatch, capsys: Out
) -> None:
    monkeypatch.setattr(cli, "load_registry", lambda: Registry([toy]))
    assert await cli.main_async(["sources"]) == cli.EXIT_OK
    assert "copies" not in capsys.readouterr().out

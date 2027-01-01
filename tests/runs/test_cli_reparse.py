"""`lawc reparse <source> --run N` (W38): the command around `reparse_run`.

It prints the new run's outcome as JSON, as `lawc backfill` does, and exits as it does:
`0` published or held, `1` quarantined or failed; `2` for a run it refuses (nothing
written) or an unknown source; `3` while another run of the source holds its lock.
"""

import json
from collections.abc import AsyncIterator, Iterator
from datetime import date
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from lawc import cli
from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.base import ParseError, RawSnapshot
from lawc.collectors.registry import RegisteredSource, Registry
from lawc.config import Settings, get_settings
from lawc.db.models import RunKind, RunVerdict
from lawc.db.session import create_session_factory
from lawc.pipeline import DefaultVerdictProvider, run_pipeline
from lawc.runs.locking import source_lock
from lawc.runs.service import RunEnvironment, ensure_source

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi

WINDOW = (date(2026, 1, 1), date(2026, 1, 31))


class NoNetwork(httpx2.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        msg = f"a re-parse sent a request: {request.url}"
        raise AssertionError(msg)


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


async def _past_run(
    env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> int:
    """A backfill that fails to parse B; the parser is fixed afterwards."""
    real = toy.collector_class.parse

    def broken(self: Any, raw: RawSnapshot) -> Any:
        if raw.ref.native_id == "B":
            msg = "a parser bug"
            raise ParseError(msg)
        return real(self, raw)

    for name in ("A", "B"):
        toy_api.add(name, version=f"{name}@2026-01-01")
    monkeypatch.setattr(toy.collector_class, "parse", broken)
    outcome = await run_pipeline(
        env, toy, kind=RunKind.BACKFILL, window=WINDOW, verdicts=DefaultVerdictProvider()
    )
    monkeypatch.setattr(toy.collector_class, "parse", real)
    env.transport = NoNetwork()
    return outcome.run.run_id


async def test_reparse_prints_the_new_run_and_exits_0_when_published(
    cli_env: RunEnvironment,
    toy_registry: Registry,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    past = await _past_run(cli_env, toy, toy_api, monkeypatch)
    capsys.readouterr()

    assert await cli.main_async(["reparse", "toy_source", "--run", str(past)]) == 0

    printed = json.loads(capsys.readouterr().out)
    assert printed["kind"] == "backfill"
    assert printed["window"] == ["2026-01-01", "2026-01-31"]
    assert (printed["parsed"], printed["failed"]) == (1, 0)
    assert printed["verdict"] == RunVerdict.PUBLISHABLE.value
    assert printed["reparse_of"] == past
    assert printed["reparse"]["by_recorded_hash"] == 1


async def test_reparse_exits_1_for_a_quarantined_run(
    cli_env: RunEnvironment,
    toy_registry: Registry,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    past = await _past_run(cli_env, toy, toy_api, monkeypatch)

    def still_broken(self: Any, raw: RawSnapshot) -> Any:
        msg = "still broken"
        raise ParseError(msg)

    monkeypatch.setattr(toy.collector_class, "parse", still_broken)
    capsys.readouterr()

    assert await cli.main_async(["reparse", "toy_source", "--run", str(past)]) == 1
    assert "quarantined" in capsys.readouterr().err


async def test_reparse_exits_2_for_a_refused_run_or_an_unknown_source(
    cli_env: RunEnvironment,
    toy_registry: Registry,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert await cli.main_async(["reparse", "toy_source", "--run", "999"]) == 2
    assert "there is no run 999" in capsys.readouterr().err
    assert await cli.main_async(["reparse", "nope", "--run", "1"]) == 2


async def test_reparse_exits_3_while_the_source_is_busy(
    cli_env: RunEnvironment,
    toy_registry: Registry,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    past = await _past_run(cli_env, toy, toy_api, monkeypatch)
    source_id = await ensure_source(cli_env, toy)
    async with source_lock(cli_env.engine, source_id, toy.key):
        assert await cli.main_async(["reparse", "toy_source", "--run", str(past)]) == 3
    assert "toy_source" in capsys.readouterr().err


# --- --all (W41) ----------------------------------------------------------------------- #


async def _quarantined_past_run(
    env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> int:
    """A backfill the health rules quarantine (it fails to parse B, 1 of 2); A stays
    staged. The parser is fixed afterwards."""
    real = toy.collector_class.parse

    def broken(self: Any, raw: RawSnapshot) -> Any:
        if raw.ref.native_id == "B":
            msg = "a parser bug"
            raise ParseError(msg)
        return real(self, raw)

    for name in ("A", "B"):
        toy_api.add(name, version=f"{name}@2026-01-01")
    monkeypatch.setattr(toy.collector_class, "parse", broken)
    outcome = await run_pipeline(env, toy, kind=RunKind.BACKFILL, window=WINDOW)
    assert outcome.publish.verdict is RunVerdict.QUARANTINED
    monkeypatch.setattr(toy.collector_class, "parse", real)
    env.transport = NoNetwork()
    return outcome.run.run_id


async def test_reparse_all_exits_0_when_every_document_is_published(
    cli_env: RunEnvironment,
    toy_registry: Registry,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    real_network: list[httpx2.Request],
) -> None:
    past = await _quarantined_past_run(cli_env, toy, toy_api, monkeypatch)
    capsys.readouterr()

    assert await cli.main_async(["reparse", "toy_source", "--run", str(past), "--all"]) == 0
    assert real_network == []  # nothing left the process

    printed = json.loads(capsys.readouterr().out)
    assert (printed["parsed"], printed["failed"]) == (2, 0)
    assert printed["verdict"] == RunVerdict.PUBLISHABLE.value
    assert printed["reparse"]["selection"] == "all"
    assert (printed["reparse"]["from_staged"], printed["reparse"]["by_recorded_hash"]) == (1, 1)


async def test_reparse_all_exits_1_when_the_new_run_is_quarantined(
    cli_env: RunEnvironment,
    toy_registry: Registry,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    real_network: list[httpx2.Request],
) -> None:
    past = await _quarantined_past_run(cli_env, toy, toy_api, monkeypatch)
    real = toy.collector_class.parse

    def still_broken(self: Any, raw: RawSnapshot) -> Any:
        if raw.ref.native_id == "B":
            msg = "still broken"
            raise ParseError(msg)
        return real(self, raw)

    monkeypatch.setattr(toy.collector_class, "parse", still_broken)
    capsys.readouterr()

    assert await cli.main_async(["reparse", "toy_source", "--run", str(past), "--all"]) == 1
    assert real_network == []  # nothing left the process
    assert "quarantined" in capsys.readouterr().err


async def test_reparse_all_exits_2_for_a_run_that_is_not_quarantined(
    cli_env: RunEnvironment,
    toy_registry: Registry,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    real_network: list[httpx2.Request],
) -> None:
    past = await _past_run(cli_env, toy, toy_api, monkeypatch)  # publishable
    capsys.readouterr()

    assert await cli.main_async(["reparse", "toy_source", "--run", str(past), "--all"]) == 2
    assert real_network == []  # nothing left the process
    err = capsys.readouterr().err
    assert "is publishable" in err and f"lawc reparse toy_source --run {past}" in err

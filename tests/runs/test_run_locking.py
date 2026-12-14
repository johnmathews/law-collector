"""Two concurrent runs of one source cannot both proceed (W5 acceptance), on real Postgres.

`run_source` holds a Postgres advisory lock per source for the whole run, on a
connection of its own. A second run of the same source, from this process or any other,
fails at once with SourceBusyError and writes no run row. The lock dies with its
connection, so a crashed worker never leaves a source locked.
"""

import asyncio
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from lawc.collectors.registry import RegisteredSource, load_source_package
from lawc.db.models import Run, RunKind
from lawc.runs.locking import SourceBusyError, source_lock
from lawc.runs.service import RunEnvironment, run_source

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
    # Whichever lost the race has already failed; let the winner finish.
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

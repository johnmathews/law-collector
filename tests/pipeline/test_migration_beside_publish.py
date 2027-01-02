"""Migration 0012 while a run of the release before it publishes: both have to finish."""

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text

from lawc.db.models import RunVerdict
from lawc.pipeline import Verdict, publish_run
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.pipeline.conftest import PipelineHarness

WAITING = "SELECT count(*) FROM pg_locks WHERE NOT granted AND mode = 'ShareLock'"


async def test_0012_waits_for_a_publish_without_a_deadlock(
    harness: "PipelineHarness", run_env: RunEnvironment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The publish has written documents, and writes its verdict on `run` last. A migration that
    locks `run` first and then waits for the documents makes Postgres end one of the two."""
    config = Config(str(Path(__file__).resolve().parents[2] / "alembic.ini"))
    url = run_env.engine.url.render_as_string(hide_password=False)
    config.attributes.update(database_url=url, configure_logging=False)
    run_id = await harness.run(harness.document("WET"))
    await asyncio.to_thread(command.downgrade, config, "0011")
    async with run_env.session_factory.begin() as session:  # today's models name it (0021)
        await session.execute(
            text("ALTER TABLE provision_version ADD COLUMN marked_search tsvector")
        )

    async def nothing(*args: Any) -> None:
        """The release before 0012 knows no `missing_version`."""

    monkeypatch.setattr("lawc.pipeline.publish.record_missing", nothing)
    migrations: list[asyncio.Task[None]] = []

    class MigrateMeanwhile:
        async def judge(self, review: object) -> Verdict:
            migrations.append(
                asyncio.create_task(asyncio.to_thread(command.upgrade, config, "0012"))
            )
            async with asyncio.timeout(20):
                while True:
                    async with run_env.session_factory() as session:
                        if await session.scalar(text(WAITING)):
                            return Verdict(RunVerdict.PUBLISHABLE, "ok")
                    await asyncio.sleep(0.05)

    outcome = await publish_run(
        run_env.session_factory,
        run_id,
        config=harness.source.config,
        provider=MigrateMeanwhile(),
    )
    assert outcome.verdict is RunVerdict.PUBLISHABLE
    async with asyncio.timeout(20):
        await migrations[0]

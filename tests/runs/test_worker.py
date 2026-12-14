"""The worker waits for the queue schema instead of crash-looping before `make migrate`.

`make up` starts the worker on a fresh volume before anyone has run the migrations.
It serves /metrics (so the healthcheck passes) and waits for procrastinate's tables.
"""

import asyncio
from collections.abc import Callable

import pytest
from alembic import command
from alembic.config import Config

from lawc.runs.jobs import conninfo_from_url
from lawc.runs.worker import QueueSchemaMissingError, wait_for_queue_schema


async def test_a_migrated_database_is_ready_at_once(fresh_database_url: str) -> None:
    await wait_for_queue_schema(conninfo_from_url(fresh_database_url), timeout=1)


async def test_an_unmigrated_database_times_out(empty_database_url: str) -> None:
    with pytest.raises(QueueSchemaMissingError, match="make migrate"):
        await wait_for_queue_schema(
            conninfo_from_url(empty_database_url), interval=0.05, timeout=0.2
        )


async def test_an_unreachable_database_is_waited_for_too() -> None:
    with pytest.raises(QueueSchemaMissingError, match="unreachable"):
        await wait_for_queue_schema(
            "postgresql://nobody:x@127.0.0.1:1/none?connect_timeout=1", interval=0.05, timeout=0.2
        )


async def test_the_wait_ends_when_the_migrations_land(
    empty_database_url: str, make_alembic_config: Callable[[str], Config]
) -> None:
    waiting = asyncio.create_task(
        wait_for_queue_schema(conninfo_from_url(empty_database_url), interval=0.05, timeout=30)
    )
    await asyncio.sleep(0.2)
    assert not waiting.done()
    await asyncio.to_thread(command.upgrade, make_alembic_config(empty_database_url), "head")
    await asyncio.wait_for(waiting, timeout=10)

"""The per-source run lock: a Postgres session-level advisory lock, held for a whole run.

`source_lock` takes `pg_try_advisory_lock(RUN_LOCK_CLASS, source_id)` on a connection of
its own, in autocommit mode, so the run's own transactions come and go while the lock
stays. It does not wait: if another session holds the lock, it raises SourceBusyError
at once. The lock is released at the end, and Postgres releases it by itself when the
connection ends, so a crashed worker cannot leave a source locked.

The lock covers every way a run starts (a procrastinate job, `lawc run`, a backfill),
because all of them go through `run_source`. procrastinate's own job `lock` keeps a
second worker from even starting a queued run of the same source.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncEngine

# The advisory-lock key space for runs: "lawc" in ASCII. The second key is the source id.
RUN_LOCK_CLASS = 0x6C617763


class SourceBusyError(RuntimeError):
    """Another run of this source holds its lock."""

    def __init__(self, source_key: str) -> None:
        self.source_key = source_key
        super().__init__(f"a run of {source_key} is already in progress; not starting another")


@asynccontextmanager
async def source_lock(engine: AsyncEngine, source_id: int, source_key: str) -> AsyncIterator[None]:
    """Hold the run lock of one source, or raise SourceBusyError without waiting."""
    connection = await engine.connect()
    try:
        await connection.execution_options(isolation_level="AUTOCOMMIT")
        acquired = await connection.scalar(
            select(func.pg_try_advisory_lock(RUN_LOCK_CLASS, source_id))
        )
        if not acquired:
            raise SourceBusyError(source_key)
        try:
            yield
        finally:
            await connection.scalar(select(func.pg_advisory_unlock(RUN_LOCK_CLASS, source_id)))
    finally:
        await connection.close()

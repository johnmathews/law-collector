"""The per-source run lock: a Postgres session-level advisory lock, held for a whole run.

`source_lock` takes `pg_try_advisory_lock(RUN_LOCK_CLASS, source_id)` on a connection of
its own, in autocommit mode, so the run's own transactions come and go while the lock
stays. It does not wait: if another session holds the lock, it raises SourceBusyError
at once. The lock is released at the end, and Postgres releases it by itself when the
connection ends, so a crashed worker cannot leave a source locked.

The lock covers every way a run starts (a procrastinate job, `lawc run`, a backfill),
because all of them go through `run_source`. procrastinate's own job `lock` keeps a
second worker from even starting a queued run of the same source.

A run can outlive the lock's connection: it waits for a Postgres that is away and then goes
on (`lawc.fetch.shared`). `SourceLock.keep` notices that and takes the lock again.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import Final

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

log = logging.getLogger("lawc.runs.locking")

# The advisory-lock key space for runs: "lawc" in ASCII. The second key is the source id.
RUN_LOCK_CLASS = 0x6C617763
RETAKE_TRIES: Final = 10
RETAKE_PAUSE_SECONDS: Final = 0.2


class SourceBusyError(RuntimeError):
    """Another run of this source holds its lock."""

    def __init__(self, source_key: str) -> None:
        self.source_key = source_key
        super().__init__(f"a run of {source_key} is already in progress; not starting another")


class SourceLock:
    """The run lock of one source, on a connection of its own. Made by `source_lock`."""

    def __init__(self, engine: AsyncEngine, source_id: int, source_key: str) -> None:
        self.source_id = source_id
        self.source_key = source_key
        self._engine = engine
        self._connection: AsyncConnection | None = None
        self._lost = False
        self._one_at_a_time = asyncio.Lock()

    async def take(self) -> None:
        """Take the lock, or raise SourceBusyError without waiting."""
        connection = await self._engine.connect()
        try:
            await connection.execution_options(isolation_level="AUTOCOMMIT")
            taken = await connection.scalar(
                select(func.pg_try_advisory_lock(RUN_LOCK_CLASS, self.source_id))
            )
        except BaseException:
            await _end(connection)
            raise
        if not taken:
            await connection.close()
            raise SourceBusyError(self.source_key)
        self._connection = connection

    def confirm(self) -> None:
        """The holder has seen that no other run came while the lock was lost."""
        self._lost = False

    async def keep(self) -> bool:
        """Make sure that the lock is held. True when it had been lost with its connection, so
        another run may have come and gone meanwhile: until `confirm` says otherwise.

        Raises SourceBusyError when the lock is taken. The holder can be another run, or the
        lost connection itself, which Postgres may keep for a while after a network fault.
        Raises the database's own error while Postgres is away; call it again then."""
        async with self._one_at_a_time:
            if self._connection is not None:
                try:
                    await self._connection.scalar(select(1))
                except SQLAlchemyError:
                    lost, self._connection, self._lost = self._connection, None, True
                    await _end(lost)
                    log.warning("lost the connection that held the run lock of %s", self.source_key)
                else:
                    return self._lost
            for _ in range(RETAKE_TRIES - 1):
                try:
                    await self.take()
                except SourceBusyError:  # a connection that is just ending lets go in a moment
                    await asyncio.sleep(RETAKE_PAUSE_SECONDS)
                else:
                    return True
            await self.take()
            return True

    async def release(self) -> None:
        """Let go of the lock, if it is still held. The connection never returns to the pool
        with it: when the unlock fails, the connection ends, and the lock with it."""
        connection, self._connection = self._connection, None
        if connection is None:
            return
        try:
            await connection.scalar(select(func.pg_advisory_unlock(RUN_LOCK_CLASS, self.source_id)))
        except SQLAlchemyError as error:
            log.warning(
                "the connection that held the run lock of %s was lost (%s)",
                self.source_key,
                type(error).__name__,
            )
            await _end(connection)
        except BaseException:
            await _end(connection)
            raise
        else:
            await connection.close()


async def _end(connection: AsyncConnection) -> None:
    """End a connection for good, whatever state it is in."""
    with suppress(SQLAlchemyError):
        await connection.invalidate()
    with suppress(SQLAlchemyError):
        await connection.close()


@asynccontextmanager
async def source_lock(
    engine: AsyncEngine, source_id: int, source_key: str
) -> AsyncIterator[SourceLock]:
    """Hold the run lock of one source, or raise SourceBusyError without waiting."""
    lock = SourceLock(engine, source_id, source_key)
    await lock.take()
    try:
        yield lock
    finally:
        await lock.release()

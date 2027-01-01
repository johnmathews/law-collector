"""`lawc runs cancel <run_id>`: end a run that was stopped by hand, so nothing publishes it.

A backfill's one-off container that is stopped (`docker stop`) while it collects closes its
run itself. One stopped while it publishes leaves the run `succeeded`, with no verdict and
with its staged items, which is exactly what the dead-publish sweep
(`lawc.runs.jobs.find_dead_publishes`) looks for, and within five minutes the worker would
publish what it staged. A killed one leaves it `running`. `cancel_run`
marks such a run `cancelled`, which the sweep, `lawc publish` and the publish job's
`republish_run` all leave alone (they only take `succeeded` runs with no verdict).

It works under the source's run lock (`lawc.runs.locking.source_lock`), the lock a run
and its publish hold from start to end: while another session holds it, the run or its
publish is still going, so it raises `SourceBusyError` and changes nothing. A run that
was already judged (published, held, quarantined, blocked) is refused: there is nothing
left to stop. A run already `cancelled` is left as it is. The run's staged items stay
until the staging retention deletes them (docs/collectors.md §7). docs/operations.md §2
says how to stop a backfill.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from lawc.db.models import Run, RunStatus, Source
from lawc.fetch.errors import CallerReplacedError
from lawc.runs.copies import kept_copies
from lawc.runs.locking import source_lock

log = logging.getLogger("lawc.runs")

CANCELLED = "cancelled"
"""The key of `run.stats` that records a cancellation by hand: `by`, `reason`, `at`."""


class UnknownRunError(LookupError):
    """No run has this id."""

    def __init__(self, run_id: int) -> None:
        self.run_id = run_id
        super().__init__(f"there is no run with id {run_id}; `lawc run` prints it as run_id")


class RunCancelledError(CallerReplacedError):
    """A person cancelled this run while it waited for a database that was away: its run lock
    was gone, so `cancel_run` found it free. The run stops, and nothing judges it."""

    def __init__(self, run_id: int, host: str = "") -> None:
        self.run_id = run_id
        msg = f"run {run_id} was cancelled by hand, so it stops and nothing of it is published"
        super().__init__(host, msg)


class CancelRefusedError(ValueError):
    """The run cannot be cancelled: it was already judged."""

    def __init__(self, run_id: int, reason: str) -> None:
        self.run_id = run_id
        super().__init__(f"run {run_id} cannot be cancelled: {reason}")


@dataclass(frozen=True, slots=True)
class Cancelled:
    """A cancelled run. `changed` is False when it was `cancelled` already; `was` is the
    status it had before."""

    run_id: int
    source_key: str
    was: str
    changed: bool
    record: dict[str, Any]

    def summary(self) -> dict[str, Any]:
        """JSON-ready values (the CLI prints them)."""
        return {
            "run_id": self.run_id,
            "source": self.source_key,
            "status": RunStatus.CANCELLED.value,
            "was": self.was,
            "changed": self.changed,
            CANCELLED: self.record,
        }


def utc_now() -> datetime:
    return datetime.now(UTC)


async def source_of(
    session_factory: async_sessionmaker[AsyncSession], run_id: int
) -> tuple[int, str]:
    """The id and the key of a run's source; UnknownRunError when there is no such run."""
    async with session_factory() as session:
        row = (
            await session.execute(
                select(Run.source_id, Source.key)
                .join(Source, Source.id == Run.source_id)
                .where(Run.id == run_id)
            )
        ).one_or_none()
    if row is None:
        raise UnknownRunError(run_id)
    source_id, key = row
    return source_id, key


async def cancel_run(
    engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    run_id: int,
    *,
    reason: str | None = None,
    now: Callable[[], datetime] = utc_now,
) -> Cancelled:
    """Mark a run stopped by hand `cancelled`, under its source's run lock.

    Sets `status` to `cancelled` and `run.stats["cancelled"]` to `{"by": "operator",
    "reason", "at"}`, keeping the rest of the stats; `finished_at` is set only for a run
    still marked `running` (a process that died). Raises UnknownRunError for an unknown
    id, SourceBusyError when another session holds the source's run lock (nothing is
    changed), and CancelRefusedError for a run that already has a verdict.
    """
    source_id, key = await source_of(session_factory, run_id)
    async with source_lock(engine, source_id, key), session_factory.begin() as session:
        run = await session.get(Run, run_id, with_for_update=True)
        if run is None:  # pragma: no cover - runs are never deleted
            raise UnknownRunError(run_id)
        was = run.status.value
        if run.status is RunStatus.CANCELLED:
            kept = run.stats.get(CANCELLED)
            record = dict(kept) if isinstance(kept, dict) else {}
            return Cancelled(run_id, key, was, changed=False, record=record)
        if run.verdict is not None:
            raise CancelRefusedError(
                run_id,
                f"it is already judged ({run.verdict.value}), so there is nothing left to "
                "stop; a held run publishes only through `lawc release`",
            )
        if run.status is RunStatus.SUCCEEDED and kept_copies(run.stats):
            raise CancelRefusedError(
                run_id, "it kept daily copies and reached its end, so there is nothing left to stop"
            )
        at = now()
        record = {"by": "operator", "reason": reason, "at": at.isoformat()}
        run.status = RunStatus.CANCELLED
        if run.finished_at is None:
            run.finished_at = at
        run.stats = {**run.stats, CANCELLED: record}
    log.warning(
        "run cancelled by hand",
        extra={"source": key, "run_id": run_id, "was": was, "reason": reason},
    )
    return Cancelled(run_id, key, was, changed=True, record=record)


__all__ = [
    "CANCELLED",
    "CancelRefusedError",
    "Cancelled",
    "RunCancelledError",
    "UnknownRunError",
    "cancel_run",
    "source_of",
    "utc_now",
]

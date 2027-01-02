"""`lawc runs close <run_id> --reason TEXT`: say that nobody needs a run's work any more.

A run that was held, rejected or refused, or that died, stays an open problem in the daily email
until its work is published (docs/daily-email.md section 4). Sometimes nobody wants that work: a
trial, a wrong window, a correction that was made again. `close_run` writes who closed the run,
why and when in `run.stats["closed"]`, and changes nothing else: not its status, its verdict or any
document. So `lawc release` still publishes a held run that was closed. Of a run that read a daily
copy, `lawc read-copies` then leaves that copy out (`lawc.runs.read_copies`). One that read a
part of a copy leaves the copy to be read.

It works under the source's run lock, as `cancel_run` does. A published run is refused: nothing is
open. So is one that `lawc runs cancel` is for: a run without a verdict that still says `running`,
or one that finished and whose publish never ran, which the dead-publish sweep would publish.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from lawc.db.models import Run, RunStatus, RunVerdict
from lawc.runs.cancel import UnknownRunError, source_of, utc_now
from lawc.runs.copies import COPIES, kept_copies
from lawc.runs.locking import source_lock

log = logging.getLogger("lawc.runs")

CLOSED = "closed"
"""The key of `run.stats` that records that a person closed the run: `by`, `reason`, `at`."""


class CloseRefusedError(ValueError):
    """The run cannot be closed: it is published, or it is one to cancel."""

    def __init__(self, run_id: int, reason: str) -> None:
        self.run_id = run_id
        super().__init__(f"run {run_id} cannot be closed: {reason}")


@dataclass(frozen=True, slots=True)
class Closed:
    """A closed run. `changed` is False when it was closed already."""

    run_id: int
    source_key: str
    changed: bool
    record: dict[str, Any]
    judged: bool = False
    """It has a verdict: an alert about that goes on until a later run of the source is judged."""

    def summary(self) -> dict[str, Any]:
        """JSON-ready values (the CLI prints them)."""
        return {
            "run_id": self.run_id,
            "source": self.source_key,
            "changed": self.changed,
            CLOSED: self.record,
        }


def _refusal(run: Run) -> str | None:
    if run.verdict is RunVerdict.PUBLISHABLE:
        return "it is published, so nothing is open"
    if kept_copies(run.stats):
        if run.status is RunStatus.RUNNING:
            return f"it is still running; `lawc runs cancel {run.id}` ends it"
        complete = run.stats[COPIES].get("complete")
        return "its copy is complete, so nothing is open" if complete else None
    if run.verdict is None and run.status in (RunStatus.RUNNING, RunStatus.SUCCEEDED):
        return (
            f"it is `{run.status.value}` and was never judged, so it could still be published; "
            f"`lawc runs cancel {run.id}` ends it"
        )
    return None


async def close_run(
    engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    run_id: int,
    *,
    reason: str,
    now: Callable[[], datetime] = utc_now,
) -> Closed:
    """Record in `run.stats["closed"]` that nobody needs the run's work, under its source's lock.

    Raises UnknownRunError for an unknown id, SourceBusyError when another session holds the
    source's run lock, and CloseRefusedError for a run that is published or that is to be
    cancelled. Nothing is changed then. A run already closed keeps its first record.
    """
    source_id, key = await source_of(session_factory, run_id)
    async with source_lock(engine, source_id, key), session_factory.begin() as session:
        run = await session.get(Run, run_id, with_for_update=True)
        if run is None:  # pragma: no cover - runs are never deleted
            raise UnknownRunError(run_id)
        if (refusal := _refusal(run)) is not None:
            raise CloseRefusedError(run_id, refusal)
        judged = run.verdict is not None
        if isinstance(kept := run.stats.get(CLOSED), dict):
            return Closed(run_id, key, changed=False, record=dict(kept), judged=judged)
        record = {"by": "operator", "reason": reason, "at": now().isoformat()}
        run.stats = {**run.stats, CLOSED: record}
    log.warning("run closed by hand", extra={"source": key, "run_id": run_id, "reason": reason})
    return Closed(run_id, key, changed=True, record=record, judged=judged)


__all__ = ["CLOSED", "CloseRefusedError", "Closed", "close_run"]

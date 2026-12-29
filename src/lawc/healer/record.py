"""What a repair session did, kept in the database (W69; docs/repair-agent.md §7.1).

- `StepLog` saves the steps while the session runs, so a session whose worker dies keeps
  the steps until then.
- `SessionOutcomes` writes what came of an attempt beside its session, so a second attempt
  overwrites nothing.
- `delete_old_texts` removes the steps, the patch, the replay and the reasons after
  `LAWC_HEALER_TEXT_DAYS` days. The row of the session stays.

A step can quote a document, so no text of one goes into a log line here, also not through
an error: a database error quotes the values it was given. Only its class is logged.
"""

import asyncio
import contextlib
import json
import logging
import math
import traceback
from collections.abc import AsyncIterator, Callable, Coroutine, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from sqlalchemy import CursorResult, delete, insert, select, update
from sqlalchemy.exc import DataError, IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.db.models.healer import AgentSession, AgentStep, Incident, IncidentState
from lawc.healer.incidents import IncidentRecord

log = logging.getLogger(__name__)

MAX_STEPS = 2000
MAX_STEP_BYTES = 2 * 1024 * 1024
"""One session's steps, together. Past either limit the steps are only counted."""
MAX_ONE_STEP_BYTES = 64 * 1024
"""A step larger than this is saved as a note of its size. The runner cuts every text to
2,000 characters, so only a step made to be large gets here."""
SAVE_EVERY_SECONDS = 2.0
SAVE_SECONDS = 15.0
"""How long one save may take."""
STOP_SAVE_SECONDS = 2.0
STOP_SECONDS = 6.0
"""How long the last steps, and the cost, may take when the worker stops. Docker kills it 60
seconds after a stop, and the jobs get 30 of them (`LAWC_WORKER_SHUTDOWN_GRACE_SECONDS`)."""
# How long the cost and the outcome of a session are tried again when the database is away.
KEEP_TRYING_SECONDS = 300.0
AGAIN_SECONDS = 10.0
ONE_TRY_SECONDS = 30.0


def _utcnow() -> datetime:
    return datetime.now(UTC)


def kind_of(error: BaseException) -> str:
    """The class of an error, and of the driver's error behind it. For the log: around a
    session a message can quote the agent, its patched code, a document or the database."""
    cause = getattr(error, "orig", None)
    return type(error).__name__ + (f" ({type(cause).__name__})" if cause is not None else "")


def without_values(error: BaseException) -> str:
    """An error in words for the incident. A database error quotes the values it was given,
    which can be the text of a session, so only its class is told."""
    if isinstance(error, SQLAlchemyError):
        return kind_of(error)
    return f"{type(error).__name__}: {error}"


def for_the_log(error: BaseException) -> dict[str, str]:
    """The class of an error and where it was raised, as fields of a log line."""
    return {
        "error": kind_of(error),
        "at": "".join(traceback.format_tb(error.__traceback__)),
    }


def _seen(task: asyncio.Task[None]) -> None:
    """Take the error of a task that nobody waits for any more, so asyncio does not log it:
    it can quote a text."""
    if not task.cancelled():
        task.exception()


async def saved_in_the_end(
    save: Callable[[], Coroutine[Any, Any, None]],
    *,
    what: str,
    session_key: str,
    stopping: bool = False,
) -> None:
    """Run `save` until the database takes it, for `KEEP_TRYING_SECONDS`, then raise its error.
    `save` must be safe to repeat. A worker that stops tries once and raises nothing: it has no
    time left, and its stop must not turn into another error."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + KEEP_TRYING_SECONDS
    while True:
        # Its own task, and not waited for at the end: a silent connection ignores a cancel.
        trying = asyncio.create_task(save(), name="lawc agent record")
        trying.add_done_callback(_seen)
        try:
            await asyncio.wait({trying}, timeout=STOP_SECONDS if stopping else ONE_TRY_SECONDS)
            if not trying.done():
                raise TimeoutError
            return trying.result()
        except (SQLAlchemyError, OSError) as error:  # TimeoutError is an OSError
            log.warning(
                "the %s of a repair session is not saved yet: %s",
                what,
                kind_of(error),
                extra={"session_key": session_key},
            )
            if stopping:
                return None
            refused = isinstance(error, IntegrityError | DataError)  # again gives the same
            if refused or loop.time() + AGAIN_SECONDS > deadline:
                raise
        finally:
            trying.cancel()
        await asyncio.sleep(AGAIN_SECONDS)


def storable(value: Any) -> Any:
    """`value` as Postgres can store it in JSON: a NUL, half a surrogate pair and a number
    that is not finite are valid for Python's `json` and refused by JSONB."""
    if isinstance(value, str):
        return value.replace("\x00", "\ufffd").encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, Mapping):
        return {storable(str(key)): storable(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [storable(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    return value


@dataclass
class StepLog:
    """The steps of one session on their way to the database.

    `add` never waits and never fails, so a slow or absent database cannot hold up a
    session. What waits is bounded by the limits, because they count every step that was
    accepted, saved or not.
    """

    sessions: async_sessionmaker[AsyncSession]
    session_key: str
    every: float = SAVE_EVERY_SECONDS
    last_save: float = SAVE_SECONDS
    max_steps: int = MAX_STEPS
    max_bytes: int = MAX_STEP_BYTES
    clock: Callable[[], datetime] = _utcnow
    saved: int = field(default=0, init=False)
    missing: int = field(default=0, init=False)
    _accepted: int = field(default=0, init=False)
    _bytes: int = field(default=0, init=False)
    _full: bool = field(default=False, init=False)
    _waiting: list[dict[str, Any]] = field(default_factory=list, init=False)
    _failing: bool = field(default=False, init=False)
    _saving: asyncio.Task[None] | None = field(default=None, init=False)
    _counted: int = field(default=0, init=False)  # `missing`, as the row has it

    def add(self, event: Any) -> None:
        """Take one step, as the runner reported it."""
        try:
            content = storable(event if isinstance(event, Mapping) else {"value": event})
            size = len(json.dumps(content, ensure_ascii=False).encode("utf-8"))
        except RecursionError:
            content, size = {"kind": "unknown", "note": "left out: nested too deeply"}, 100
        if size > MAX_ONE_STEP_BYTES:
            kind = storable(str(content.get("kind")))[:40]
            content = {"kind": kind, "note": f"left out: {size:,} bytes"}
            size = 100
        if self._full or self._accepted >= self.max_steps or self._bytes + size > self.max_bytes:
            self._full = True
            self.missing += 1
            return
        self._accepted += 1
        self._bytes += size
        self._waiting.append({"nth": self._accepted, "at": self.clock(), "content": content})

    @contextlib.asynccontextmanager
    async def saving(self) -> AsyncIterator["StepLog"]:
        """Save every `every` seconds while the session runs. `finish` saves the rest."""

        async def watch() -> None:
            while True:
                await asyncio.sleep(self.every)
                await self._try_save()

        watching = asyncio.create_task(watch(), name="lawc agent steps")
        try:
            yield self
        except asyncio.CancelledError:  # the worker stops, and has no time left
            self.last_save = min(self.last_save, STOP_SAVE_SECONDS)
            raise
        finally:
            watching.cancel()
            await asyncio.wait({watching})

    async def finish(self) -> None:
        """Save what still waits, now that the session is over. What the database does not
        take is counted as missing."""
        while await self._try_save():
            if not self._waiting and self.missing == self._counted:
                return
        self.missing += len(self._waiting)
        self._waiting.clear()
        log.warning(
            "steps of a repair session are lost: the database did not take them",
            extra={"session_key": self.session_key, "steps": self.missing},
        )
        if self._saving is not None and not self._saving.done():
            self._saving.cancel()  # a silent connection: no other try, and no wait for its end
            return
        await self._try_save()  # the count alone

    async def _try_save(self) -> bool:
        # A save on a silent connection does not end at a cancel. So it goes on by itself, no
        # second one starts beside it, and nothing waits for it longer than `last_save`.
        if self._saving is None or self._saving.done():
            self._saving = asyncio.create_task(self._save(), name="lawc agent save")
            self._saving.add_done_callback(_seen)
        try:
            await asyncio.wait({self._saving}, timeout=self.last_save)
            if not self._saving.done():
                raise TimeoutError
            self._saving.result()
        except Exception as error:  # the session goes on; the steps wait for the next try
            if not self._failing:
                log.warning(
                    "steps of a repair session not saved yet: %s",
                    kind_of(error),
                    extra={"session_key": self.session_key, "steps": len(self._waiting)},
                )
            self._failing = True
            return False
        self._failing = False
        return True

    async def _save(self) -> None:
        """Save what waits, in one transaction. A step leaves the queue once it is in."""
        batch, missing = list(self._waiting), self.missing
        if not batch and missing == self._counted:
            return
        async with self.sessions() as session, session.begin():
            row = await session.scalar(
                select(AgentSession.id).where(AgentSession.session_key == self.session_key)
            )
            if row is None:
                msg = "the session has no row"
                raise LookupError(msg)
            if batch:
                # A save that was cut off can have been committed all the same.
                there = await session.scalars(
                    select(AgentStep.nth).where(
                        AgentStep.session_id == row, AgentStep.nth >= batch[0]["nth"]
                    )
                )
                known = set(there)
                new = [{"session_id": row, **step} for step in batch if step["nth"] not in known]
                if new:
                    await session.execute(insert(AgentStep), new)
            await session.execute(
                update(AgentSession)
                .where(AgentSession.id == row)
                .values(steps=self.saved + len(batch), steps_missing=missing)
            )
        self.saved += len(batch)
        self._counted = missing
        del self._waiting[: len(batch)]


class OutcomeWriter(Protocol):
    """Where the driver writes what came of an attempt."""

    async def __call__(
        self,
        incident: IncidentRecord,
        *,
        session_key: str,
        proposal: Mapping[str, Any] | None,
        replay: Mapping[str, Any] | None,
    ) -> None: ...


class SessionOutcomes:
    """An `OutcomeWriter` on `agent_session`."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def __call__(
        self,
        incident: IncidentRecord,
        *,
        session_key: str,
        proposal: Mapping[str, Any] | None,
        replay: Mapping[str, Any] | None,
    ) -> None:
        delivered = incident.state in {IncidentState.FIX_PROPOSED, IncidentState.PARTLY_HEALED}
        async with self._sessions() as session, session.begin():
            await session.execute(
                update(AgentSession)
                .where(AgentSession.session_key == session_key)
                .values(
                    outcome=incident.state,
                    outcome_detail=storable(incident.detail),
                    proposal=storable(proposal),
                    replay=storable(replay),
                    pr_number=incident.pr_number if delivered else None,
                    pr_url=incident.pr_url if delivered else None,
                )
            )


@dataclass(frozen=True)
class DeletedTexts:
    """What `delete_old_texts` did: sessions emptied, and closed incidents."""

    sessions: int
    incidents: int


async def delete_old_texts(
    sessions: async_sessionmaker[AsyncSession],
    *,
    older_than: timedelta,
    now: datetime | None = None,
) -> DeletedTexts:
    """Delete the texts of sessions that ended more than `older_than` ago: their steps,
    patch and replay, the reasons in words, and the copy of the patch and replay on an
    incident that was closed as long ago. An incident that is still open keeps its copy,
    whatever its age."""
    now = now or _utcnow()
    cutoff = now - older_than
    async with sessions() as session, session.begin():
        old = list(
            await session.scalars(
                update(AgentSession)
                .where(AgentSession.finished_at < cutoff, AgentSession.texts_deleted_at.is_(None))
                .values(
                    proposal=None,
                    replay=None,
                    ended_detail=None,
                    outcome_detail=None,
                    texts_deleted_at=now,
                )
                .returning(AgentSession.id)
            )
        )
        if old:
            await session.execute(delete(AgentStep).where(AgentStep.session_id.in_(old)))
        closed: CursorResult[Any] = await session.execute(  # type: ignore[assignment]
            update(Incident)
            .where(
                Incident.closed_at < cutoff,
                Incident.state == IncidentState.HEALED,
                # Written as JSON null by the incident store, so both kinds of nothing.
                Incident.proposal["diff"].is_not(None) | Incident.replay["total"].is_not(None),
            )
            .values(proposal=None, replay=None)
        )
        incidents = closed.rowcount
    if old or incidents:
        log.info(
            "texts of old repair sessions deleted",
            extra={"sessions": len(old), "incidents": incidents},
        )
    return DeletedTexts(sessions=len(old), incidents=incidents)

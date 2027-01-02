"""The run of a source that only keeps daily copies (`collect_only = true`, W4).

Some portals serve only today's text, so what changes between two copies is lost for good. Such a
source is collected every day before its reader exists: `collect` runs `run_source` with a
`Copying` (`lawc.runs.copies`) in place of a sink. Nothing is parsed, staged, judged or published.
`lawc.runs.read_copies` reads the copies when the source has its reader.

A run goes on from a run before it that is not complete, and `again_in` says when the worker tries
an incomplete one again. In the worker it takes turns with the other runs (`TURN`).
docs/collectors.md §6.6.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from itertools import takewhile
from typing import Any
from zoneinfo import ZoneInfo

from croniter import croniter
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Run, RunKind, RunStatus, Source
from lawc.db.models.copies import FetchCopy
from lawc.runs.copies import COPIES, GAVE_WAY, Copy, Copying, copies_of, day_in, start_of
from lawc.runs.service import (
    RunEnvironment,
    RunOutcome,
    check_arguments,
    discovery_start,
    holding_source,
    run_source,
)

log = logging.getLogger("lawc.runs")

TURN = timedelta(minutes=90)
"""So long a copy holds the worker, which makes one run at a time. Then it ends between two
documents and is queued again, behind the runs that wait. A slow portal can need a whole day."""


class CollectOnlyError(ValueError):
    """The run cannot be made; the message says why. Nothing was written."""


@dataclass(frozen=True, slots=True)
class CopyOutcome:
    """The run (`run_source`'s outcome), and what its copy is (`stats.copies`)."""

    run: RunOutcome
    copies: dict[str, Any]

    @property
    def complete(self) -> bool:
        return bool(self.copies["complete"])

    @property
    def gave_way(self) -> bool:
        """Whether its turn was over before it was done."""
        return GAVE_WAY in self.copies["why"]

    def summary(self) -> dict[str, Any]:
        """As JSON-ready values (the CLI prints them; the job returns them)."""
        return {**self.run.summary(), COPIES: self.copies}


def no_backfill(source_key: str) -> str:
    """Why a source that only keeps copies takes no backfill, and what to do instead."""
    return (
        f"{source_key} only keeps daily copies, and a backfill is none: its days could not be "
        f"told from a daily copy later. `lawc run {source_key} --since TIME` asks for earlier "
        "days as part of today's copy"
    )


async def collect(
    env: RunEnvironment,
    source: RegisteredSource,
    *,
    kind: RunKind = RunKind.MANUAL,
    since: datetime | None = None,
    route: str | None = None,
    reuse_run: int | None = None,
    turn: timedelta | None = None,
) -> CopyOutcome:
    """Run `source` once and keep each answer. Nothing is published.

    `since` and `route` are `run_source`'s. `reuse_run` names a run to go on from; without it the
    run decides that itself (`_to_go_on_from`). `turn` ends the run after that time, for the
    worker; not one with a later start than was due, as nothing goes on from it. Raises
    CollectOnlyError, and what `run_source` raises, before anything is written.
    """
    if not source.config.collect_only:
        msg = (
            f"{source.key} publishes what it collects: its source.toml has no collect_only = true. "
            f"`lawc run {source.key}` collects and publishes it"
        )
        raise CollectOnlyError(msg)
    if kind is RunKind.BACKFILL:
        raise CollectOnlyError(no_backfill(source.key))
    chosen = check_arguments(source, kind, since, None, route)
    async with holding_source(env, source) as lock:
        due = await _due(env, source)
        async with env.session_factory() as session:
            had = await copies_of(session, source)
            if reuse_run is None:
                before = await _to_go_on_from(session, source, had, chosen, due)
            else:
                before = await _named(session, source, had, chosen, reuse_run)
        copies = Copying(
            env.session_factory,
            lock.source_id,
            env.blobstore,
            source=source,
            primary=chosen == _primary(source),
            first_copy=_is_first(had),
            goes_on_from=before.runs if before is not None else (),
            began=_began(source, before, first_copy=_is_first(had)),
            turn=turn if since is None or since <= due else None,
            turns=_turns_before(had, before) if turn is not None else (),
            clock=env.clock,
        )
        if before is not None:
            log.info(
                "going on from run %d: what it was answered is not asked again",
                before.run_id,
                extra={"source": source.key, "goes_on_from": list(before.runs)},
            )
            # The same questions, so the same answers fit. But not a start that is later than due,
            # which one that a person named can have: the days before it would be left out again.
            since = since or min(before.since or due, due)
        run = await run_source(
            replace(env, copies=copies, progress=copies.progress),
            source,
            kind=kind,
            since=since,
            route=route,
            held=lock,
        )
    outcome = CopyOutcome(run, copies.stats)
    if outcome.gave_way:
        log.info(
            "run %d gave way: its turn was over before the copy of %s was done",
            run.run_id,
            source.key,
            extra={"source": source.key, "run_id": run.run_id},
        )
    elif not outcome.complete:
        log.warning(
            "the copy that run %d made of %s is not complete: %s",
            run.run_id,
            source.key,
            "; ".join(outcome.copies["why"]),
            extra={"source": source.key, "run_id": run.run_id},
        )
    return outcome


async def _due(env: RunEnvironment, source: RegisteredSource) -> datetime:
    """Where a run has to start at the latest for a complete copy, as `run_source` judges it."""
    return await discovery_start(env.session_factory, source, published=True)


def _primary(source: RegisteredSource) -> str:
    return source.create().routes()[0].name


def _is_late(copy: Copy, due: datetime) -> bool:
    """Whether a person gave the run a later start than was due: it leaves days out."""
    return copy.since is not None and copy.since > due


def _is_first(had: list[Copy]) -> bool:
    """Whether the source still has to get its first complete copy."""
    return not any(copy.complete for copy in had)


def _began(source: RegisteredSource, before: Copy | None, *, first_copy: bool) -> datetime | None:
    """When the copy began that goes on from `before`, or None for one that begins now.

    `before` can have run over midnight, and only what it got since then counts for today. So
    today's copy began at midnight, or what is asked by the day would be that of yesterday."""
    if before is None or first_copy:
        return before.began if before is not None else None
    return max(before.began, start_of(source, day_in(source, datetime.now(UTC))))


def _turns_before(had: list[Copy], before: Copy | None) -> list[int]:
    """The runs that gave way one after the other, up to `before`, which the next one goes on
    from."""
    gave_way = {copy.run_id: copy.gave_way for copy in had}
    return list(takewhile(lambda run: gave_way.get(run, False), before.runs if before else ()))


async def _last_answer(session: AsyncSession, copy: Copy) -> datetime | None:
    answered: datetime | None = await session.scalar(
        select(func.max(FetchCopy.fetched_at)).where(FetchCopy.run_id.in_(copy.runs))
    )
    return answered


async def _to_go_on_from(
    session: AsyncSession, source: RegisteredSource, had: list[Copy], route: str, due: datetime
) -> Copy | None:
    """The run before this one, when this one can take its answers over, or None.

    Runs of another route, and those that a person gave a later start than was due, are passed
    over. Who goes on from such a start leaves the same days out, and so would every run after it.

    Yesterday's answers are not today's, so only a run that was still answered today counts, and
    of its answers only today's (`Copying`). The exception is a source's first copy, which can
    take days and has to outlive each restart of the worker. It too is asked anew once a run has
    reached its end, or stopped at a portal that gave no answer: documents that always fail would
    otherwise keep the old answers of all others for ever."""
    fits = (copy for copy in reversed(had) if copy.route == route and not _is_late(copy, due))
    last = next(fits, None)
    if last is None or last.complete:
        return None
    if (answered := await _last_answer(session, last)) is None:
        return None
    today = day_in(source, answered) == day_in(source, datetime.now(UTC))
    cut_short = last.status is not RunStatus.SUCCEEDED and not last.silent
    return last if today or (_is_first(had) and cut_short) else None


async def _named(
    session: AsyncSession, source: RegisteredSource, had: list[Copy], route: str, run_id: int
) -> Copy:
    """The run that a person named to go on from, or CollectOnlyError."""
    copy = next((copy for copy in had if copy.run_id == run_id), None)
    if copy is None:
        key = await session.scalar(
            select(Source.key).join(Run, Run.source_id == Source.id).where(Run.id == run_id)
        )
        if key is None:
            msg = f"there is no run {run_id}"
        elif key != source.key:
            msg = f"run {run_id} is a run of {key}, not of {source.key}"
        else:
            msg = f"run {run_id} kept no copies, so there is nothing to go on from"
        known = [str(copy.run_id) for copy in had if not copy.complete][-5:]
        if known:
            msg += f". Runs of {source.key} that are not complete: {', '.join(known)}"
        raise CollectOnlyError(msg)
    if copy.complete:
        msg = f"run {run_id} cannot be gone on from: its copy is complete"
        raise CollectOnlyError(msg)
    if copy.route != route:
        msg = (
            f"run {run_id} went through route {copy.route}, and this one goes through {route}: "
            "the answers of one do not fit the other"
        )
        raise CollectOnlyError(msg)
    answered = await _last_answer(session, copy)
    day = day_in(source, answered) if answered is not None else copy.day
    if not _is_first(had) and day != day_in(source, datetime.now(UTC)):
        msg = (
            f"run {run_id} cannot be gone on from: its last answer is of {day}, and today's copy "
            f"needs today's answers. `lawc run {source.key}` asks for all of them"
        )
        raise CollectOnlyError(msg)
    return copy


# --- again on the same day --------------------------------------------------------------- #


def same_day(source: RegisteredSource, now: datetime, later: datetime) -> bool:
    """Whether both are on one day of the source: a try after midnight is the next day's copy."""
    return day_in(source, now) == day_in(source, later)


class NextTurn(StrEnum):
    """What the worker does with a queued turn when it starts."""

    GOES_ON = "goes_on"
    TODAYS_COPY = "todays_copy"
    """Its day is over, and while it waited it kept the daily run of today out of the queue, which
    takes one run of a source."""
    DAY_OVER = "day_over"
    DONE = "done"
    """Another run has completed the copy meanwhile."""
    SWITCHED_OFF = "switched_off"


async def next_turn(
    env: RunEnvironment,
    source: RegisteredSource,
    run_id: int,
    *,
    kind: RunKind,
    route: str | None,
) -> NextTurn:
    """What to do with the turn that was queued when the run `run_id` gave way. None begins on a
    later day: the next daily run makes the copy of its own day, and the night is for others."""
    if kind is RunKind.SCHEDULED and not source.config.enabled:
        return NextTurn.SWITCHED_OFF
    now = datetime.now(UTC)
    async with env.session_factory() as session:
        had = await copies_of(session, source)
    gave_way = next((copy for copy in had if copy.run_id == run_id), None)
    if gave_way is not None and same_day(source, gave_way.started_at, now):
        later = any(copy.complete and copy.run_id > run_id for copy in had)
        # Another route has other documents, so a complete copy is not what this one was to make.
        done = later and route in (None, _primary(source))
        return NextTurn.DONE if done else NextTurn.GOES_ON
    schedule, today = source.config.schedule, day_in(source, now)
    here = now.astimezone(ZoneInfo(schedule.timezone))
    was_due = croniter(schedule.cron, here).get_prev(datetime).date() == today
    has_one = any(copy.complete and copy.day == today for copy in had)
    missed = source.config.enabled and was_due and not has_one
    return NextTurn.TODAYS_COPY if missed else NextTurn.DAY_OVER


async def again_in(
    env: RunEnvironment,
    source: RegisteredSource,
    outcome: CopyOutcome,
    *,
    window: timedelta,
    delay_after: Callable[[int], int | None],
) -> int | None:
    """Seconds until the worker tries an incomplete copy again, or None when it does not.

    `delay_after` is the rule of every automatic run (`lawc.runs.jobs.rerun_delay`): it gets the
    number of incomplete runs in `window` since the last complete one. A run that was cancelled is
    no failed try. Nor is one that a person gave another route or a later start than was due: it
    can never be complete, and is not made again. After a refusal the portal is closed, and only
    the owner opens it.

    One that gave way waits for its next turn at once, however many it had: that is no try."""
    if outcome.complete:
        return None
    if outcome.gave_way:
        return 0  # `next_turn` looks whether there is still something to do
    now = datetime.now(UTC)
    async with env.session_factory() as session:
        refused = await session.scalar(
            select(Run.stats.has_key("closed_host")).where(Run.id == outcome.run.run_id)
        )
        had = await copies_of(session, source)
    due, primary = await _due(env, source), _primary(source)
    in_part = {copy.run_id for copy in had if copy.route != primary or _is_late(copy, due)}
    if refused or outcome.run.run_id in in_part:
        return None
    tries = 0
    for copy in reversed(had):
        if copy.complete or copy.started_at < now - window:
            break
        tries += copy.status is not RunStatus.CANCELLED and copy.run_id not in in_part
    delay = delay_after(tries)
    if delay is None or not same_day(source, now, now + timedelta(seconds=delay)):
        return None
    return delay


__all__ = [
    "TURN",
    "CollectOnlyError",
    "CopyOutcome",
    "NextTurn",
    "again_in",
    "collect",
    "next_turn",
    "no_backfill",
    "same_day",
]

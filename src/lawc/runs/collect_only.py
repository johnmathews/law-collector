"""The run of a source that only keeps daily copies (`collect_only = true`, W4).

Some portals serve only today's text, so what changes between two copies is lost for good. Such a
source is collected every day before its reader exists: `collect` runs `run_source` with a
`Copying` (`lawc.runs.copies`) in place of a sink. Nothing is parsed, staged, judged or published.
`lawc.runs.read_copies` reads the copies when the source has its reader.

A run goes on from a run before it that is not complete, and `again_in` says when the worker tries
an incomplete one again. docs/collectors.md §6.6.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Run, RunKind, RunStatus, Source
from lawc.db.models.copies import FetchCopy
from lawc.runs.copies import COPIES, Copy, Copying, copies_of, day_in
from lawc.runs.service import (
    RunEnvironment,
    RunOutcome,
    check_arguments,
    holding_source,
    run_source,
)

log = logging.getLogger("lawc.runs")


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
) -> CopyOutcome:
    """Run `source` once and keep each answer. Nothing is published.

    `since` and `route` are `run_source`'s. `reuse_run` names a run to go on from; without it the
    run decides that itself (`_to_go_on_from`). Raises CollectOnlyError, and what `run_source`
    raises, before anything is written.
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
        async with env.session_factory() as session:
            had = await copies_of(session, source)
            if reuse_run is None:
                before = await _to_go_on_from(session, source, had, chosen)
            else:
                before = await _named(session, source, had, chosen, reuse_run)
        copies = Copying(
            env.session_factory,
            lock.source_id,
            env.blobstore,
            primary=chosen == source.create().routes()[0].name,
            goes_on_from=before.runs if before is not None else (),
            began=before.began if before is not None else None,
        )
        if before is not None:
            log.info(
                "going on from run %d: what it was answered is not asked again",
                before.run_id,
                extra={"source": source.key, "goes_on_from": list(before.runs)},
            )
            since = since or before.since  # the same questions, so the same answers fit
        run = await run_source(
            replace(env, copies=copies, progress=copies.progress),
            source,
            kind=kind,
            since=since,
            route=route,
            held=lock,
        )
    outcome = CopyOutcome(run, copies.stats)
    if not outcome.complete:
        log.warning(
            "the copy that run %d made of %s is not complete: %s",
            run.run_id,
            source.key,
            "; ".join(outcome.copies["why"]),
            extra={"source": source.key, "run_id": run.run_id},
        )
    return outcome


async def _to_go_on_from(
    session: AsyncSession, source: RegisteredSource, had: list[Copy], route: str
) -> Copy | None:
    """The run before this one, when this one can take its answers over, or None.

    Yesterday's answers are not today's, so only a run that was still answered today counts. The
    exception is a source's first copy, which can take days and has to outlive each restart of the
    worker. It too is asked anew once a run has reached its end: one document that always fails
    would otherwise keep the old answers of all others for ever."""
    if not had or had[-1].complete or had[-1].route != route:
        return None
    last = had[-1]
    answered = await session.scalar(
        select(func.max(FetchCopy.fetched_at)).where(FetchCopy.run_id.in_(last.runs))
    )
    if answered is None:
        return None
    today = day_in(source, answered) == day_in(source, datetime.now(UTC))
    first = not any(copy.complete for copy in had) and last.status is not RunStatus.SUCCEEDED
    return last if today or first else None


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
    return copy


# --- again on the same day --------------------------------------------------------------- #


def same_day(source: RegisteredSource, now: datetime, later: datetime) -> bool:
    """Whether both are on one day of the source: a try after midnight is the next day's copy."""
    return day_in(source, now) == day_in(source, later)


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
    no failed try. After a refusal the portal is closed, and only the owner opens it."""
    if outcome.complete:
        return None
    now = datetime.now(UTC)
    async with env.session_factory() as session:
        refused = await session.scalar(
            select(Run.stats.has_key("closed_host")).where(Run.id == outcome.run.run_id)
        )
        had = await copies_of(session, source)
    if refused:
        return None
    tries = 0
    for copy in reversed(had):
        if copy.complete or copy.started_at < now - window:
            break
        tries += copy.status is not RunStatus.CANCELLED
    delay = delay_after(tries)
    if delay is None or not same_day(source, now, now + timedelta(seconds=delay)):
        return None
    return delay


__all__ = ["CollectOnlyError", "CopyOutcome", "again_in", "collect", "no_backfill", "same_day"]

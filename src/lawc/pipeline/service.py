"""`run_pipeline`: one run of one source, staged, judged and published.

Scheduled jobs, `lawc run` and `lawc backfill` all go through it:

1. `since` defaults to the start of the source's last *published* run on its primary
   route (verdict `publishable`, not a backfill) minus `overlap_hours`, or
   `initial_lookback_days` ago (`lawc.runs.service.discovery_start`), so the items of a
   held or quarantined run, and what a fallback route missed, are discovered again;
2. `run_source` runs the collector with a `StagingSink`: what it finds goes to
   `staged_item`, nothing a client reads;
3. `publish_run` asks the verdict provider (W6's default rules unless one is given)
   and publishes only a `publishable` run.

A run that is cancelled is never judged (its verdict stays NULL); its staged rows stay.

The source's run lock is held from the start of the run to the end of its publish
(`holding_source`), so a live publish always shows as a held lock. A run whose publish
died (`succeeded`, verdict NULL: the process was killed, or the transaction failed) is
published again by `republish_run`: the worker's maintenance job queues it
(`lawc.runs.jobs.recover_dead_publishes`), and `lawc publish <run_id>` asks for it by
hand. Publishing is one transaction, so a dead publish wrote nothing and a second one is
safe (docs/pipeline.md §8).
"""

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any, Literal, NamedTuple

from sqlalchemy import Text, cast, func, select, update

from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Run, RunKind, RunStatus
from lawc.pipeline.publish import PublishOutcome, publish_run, quarantine_unpublished
from lawc.pipeline.staging import StagingSink, staging_cutoff
from lawc.pipeline.verdicts import Verdict, VerdictProvider, default_verdict_provider
from lawc.runs.cancel import RunCancelledError
from lawc.runs.copies import COPIES
from lawc.runs.locking import SourceBusyError
from lawc.runs.service import (
    RunEnvironment,
    RunOutcome,
    check_arguments,
    discovery_start,
    holding_source,
    run_source,
)
from lawc.runs.text_check import check_open

log = logging.getLogger("lawc.pipeline")

PUBLISH_RECOVERIES = "publish_recoveries"
"""The `run.stats` key counting the times a run's publish was started again after it died."""
PUBLISH_RECOVERY_LIMIT = 2
"""Publishes started again, at most, for a run whose publish died. When the last one dies
too, the next attempt quarantines the run instead (`check="apply"`): a publish that keeps
dying (the same out-of-memory kill) does not loop every five minutes."""

__all__ = [
    "PUBLISH_RECOVERIES",
    "PUBLISH_RECOVERY_LIMIT",
    "PipelineOutcome",
    "Republished",
    "Verdict",
    "published_since",
    "republish_run",
    "run_pipeline",
]


@dataclass(frozen=True, slots=True)
class PipelineOutcome:
    """The run (`run_source`'s outcome) and its verdict and publication."""

    run: RunOutcome
    publish: PublishOutcome

    def summary(self) -> dict[str, Any]:
        """The run's summary plus the verdict and the change summary, as JSON values."""
        published = self.publish.summary()
        return {
            **self.run.summary(),
            "verdict": published["verdict"],
            "verdict_reason": published["verdict_reason"],
            "published": published["published"],
            "events": published["events"],
            "changes": published["changes"],
        }


async def published_since(env: RunEnvironment, source: RegisteredSource) -> datetime:
    """Where discovery starts: the last published primary run's start minus the overlap.

    `discovery_start` is the rule, shared with `run_source`. Reads only: it writes nothing.
    """
    return await discovery_start(env.session_factory, source, published=True)


def _with(
    stats: Callable[[], dict[str, Any]], others: Callable[[], dict[str, Any]] | None
) -> Callable[[], dict[str, Any]]:
    return lambda: {**stats(), **(others() if others is not None else {})}


async def run_pipeline(
    env: RunEnvironment,
    source: RegisteredSource,
    *,
    kind: RunKind = RunKind.MANUAL,
    since: datetime | None = None,
    window: tuple[date, date] | None = None,
    route: str | None = None,
    works: Sequence[str] | None = None,
    verdicts: VerdictProvider | None = None,
) -> PipelineOutcome:
    """Run `source` once, stage what it finds, judge the run and publish it if healthy.

    Arguments are `run_source`'s, plus `verdicts`: the provider that judges the run
    (default `default_verdict_provider()`). Raises what `run_source` raises
    (SourceBusyError, ValueError for a bad argument) before anything is judged. The
    source's run lock is held until the publish ends, so a live publish is never taken
    for a dead one (`republish_run`).
    """
    if source.config.collect_only:
        msg = (
            f"{source.key} only keeps daily copies (collect_only = true in its source.toml), so "
            "its runs publish nothing: lawc.runs.collect_only.collect makes them"
        )
        raise ValueError(msg)
    check_arguments(source, kind, since, window, route, works)  # before anything is written
    sink = StagingSink(env.session_factory, blobstore=env.blobstore, reader=source.reader())
    if env.seen_at is not None:
        sink.now = env.seen_at
    env = replace(env, extra_stats=_with(sink.stats, env.extra_stats))
    async with holding_source(env, source) as lock:  # until the run is published (§8)
        if since is None and window is None and kind is not RunKind.BACKFILL:
            since = await published_since(env, source)
        run = await run_source(
            env,
            source,
            kind=kind,
            since=since,
            window=window,
            route=route,
            works=works,
            sink=sink,
            held=lock,
        )
        publish = await publish_run(
            env.session_factory,
            run.run_id,
            config=source.config,
            provider=verdicts if verdicts is not None else default_verdict_provider(),
        )
    if kind is not RunKind.BACKFILL:  # after the publish, with the texts that are live now
        try:
            await check_open(env.session_factory, env.blobstore, source)
        except asyncio.CancelledError:
            # The worker is stopping. This run is done and published, so its job ends as done
            # and nobody runs it again. The open texts wait for the next run.
            log.info(
                "stopped while the open texts were compared again", extra={"source": source.key}
            )
            if (task := asyncio.current_task()) is not None:
                task.uncancel()
    return PipelineOutcome(run=run, publish=publish)


RepublishStatus = Literal["published", "busy", "not_pending", "expired", "quarantined"]


@dataclass(frozen=True, slots=True)
class Republished:
    """What `republish_run` did: `published` (judged now; `publish` says how), `busy`
    (a run or publish of the source holds its lock: nothing done), `not_pending` (the
    run is judged, unfinished or unknown: nothing done), `expired` (it finished before
    the staging cutoff, so its staged items are being deleted: nothing done) or
    `quarantined` (its attempts are spent)."""

    run_id: int
    status: RepublishStatus
    publish: PublishOutcome | None = None

    def summary(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": self.status,
            "publish": self.publish.summary() if self.publish is not None else None,
        }


class _Pending(NamedTuple):
    attempts: int
    expired: bool


async def _pending(
    env: RunEnvironment, run_id: int, source_id: int, cutoff: datetime
) -> _Pending | None:
    """The run's publish recoveries so far, and whether it finished before the staging
    `cutoff`, if it is the source's, `succeeded` and unjudged; else None. A run that only kept
    copies waits for nothing."""
    async with env.session_factory() as session:
        row = (
            await session.execute(
                select(Run.stats, Run.finished_at < cutoff).where(
                    Run.id == run_id,
                    Run.source_id == source_id,
                    Run.status == RunStatus.SUCCEEDED,
                    Run.verdict.is_(None),
                    ~Run.stats.has_key(COPIES),
                )
            )
        ).one_or_none()
    if row is None:
        return None
    stats, expired = row
    return _Pending(attempts=int(stats.get(PUBLISH_RECOVERIES, 0)), expired=bool(expired))


async def _count_attempt(env: RunEnvironment, run_id: int, attempts: int) -> None:
    """Record the attempt before it starts, in a transaction of its own: a publish that
    dies takes its own transaction with it, never this count."""
    async with env.session_factory.begin() as session:
        await session.execute(
            update(Run)
            .where(Run.id == run_id)
            .values(stats=Run.stats.op("||")(func.jsonb_build_object(PUBLISH_RECOVERIES, attempts)))
        )


async def _take_back_attempt(env: RunEnvironment, run_id: int, attempts: int) -> None:
    """Restore the count as it was before a republish that was cancelled (a stopping
    worker), not killed: a deploy is no death. Only while the run is still unjudged."""
    stats = (
        Run.stats.op("||")(func.jsonb_build_object(PUBLISH_RECOVERIES, attempts))
        if attempts
        else Run.stats.op("-")(cast(PUBLISH_RECOVERIES, Text))
    )
    async with env.session_factory.begin() as session:
        await session.execute(
            update(Run).where(Run.id == run_id, Run.verdict.is_(None)).values(stats=stats)
        )


async def republish_run(
    env: RunEnvironment,
    source: RegisteredSource,
    run_id: int,
    *,
    provider: VerdictProvider,
    retention: timedelta,
    limit: int | None = PUBLISH_RECOVERY_LIMIT,
) -> Republished:
    """Publish again a run whose publish died: `succeeded`, verdict NULL.

    Holds the source's run lock throughout, so it never runs beside a run or another
    publish of the source: when the lock is taken it does nothing (`busy`). It counts
    the attempt in `run.stats["publish_recoveries"]` (committed first), then publishes
    as the pipeline would (`publish_run`); an error it raises (the process dying is the
    case it exists for) leaves the run as it was, with the attempt counted. A
    cancellation (a stopping worker: a deploy) takes the attempt back, in a transaction
    of its own, and is raised again. With `limit`
    attempts spent, it quarantines the run instead (`quarantine_unpublished`). `limit`
    None (`lawc publish`, a person's decision) never quarantines.

    A run that finished before the staging cutoff (`staging_cutoff(retention)`, the
    retention job's own) is left alone (`expired`): the retention job deletes its staged
    items, so what is left is not the run. Checked under the lock, which the retention
    job respects, so no item of a run it publishes is deleted meanwhile.
    """
    try:
        async with holding_source(env, source) as lock:
            pending = await _pending(env, run_id, lock.source_id, staging_cutoff(retention))
            extra = {"source": source.key, "run_id": run_id}
            if pending is None:
                log.info("republish skipped: the run is not waiting for a publish", extra=extra)
                return Republished(run_id, "not_pending")
            attempts = pending.attempts
            extra["attempts"] = attempts
            if pending.expired:
                log.warning(
                    "republish skipped: the run finished before the staging retention, so "
                    "its staged items are being deleted; later runs discover its items again",
                    extra=extra,
                )
                return Republished(run_id, "expired")
            if limit is not None and attempts >= limit:
                reason = (
                    f"its publish died {attempts + 1} times (the process was killed, out of "
                    "memory perhaps, or the transaction failed), so it is quarantined; "
                    "nothing was published and the raw data stays staged"
                )
                log.error("publish died too often: run quarantined", extra=extra)
                outcome = await quarantine_unpublished(
                    env.session_factory, run_id, reason=reason, provider=provider
                )
                return Republished(run_id, "quarantined", outcome)
            await _count_attempt(env, run_id, attempts + 1)
            log.warning(
                "publishing again a run whose publish died",
                extra={**extra, "attempts": attempts + 1},
            )
            try:
                outcome = await publish_run(
                    env.session_factory, run_id, config=source.config, provider=provider
                )
            except asyncio.CancelledError:
                # A stopping worker cancelled it (SIGTERM past the grace): the publish
                # rolled back, and it did not die. A killed process never gets here, so
                # its attempt stays counted.
                await asyncio.shield(_take_back_attempt(env, run_id, attempts))
                log.warning("republish cancelled: its attempt is not counted", extra=extra)
                raise
            return Republished(run_id, "published", outcome)
    except RunCancelledError as by_hand:  # after `_pending` looked
        log.warning("%s", by_hand, extra={"source": source.key, "run_id": run_id})
        return Republished(run_id, "not_pending")
    except SourceBusyError:
        log.info(
            "republish skipped: a run or publish of the source holds its lock",
            extra={"source": source.key, "run_id": run_id},
        )
        return Republished(run_id, "busy")

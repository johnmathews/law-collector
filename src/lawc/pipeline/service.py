"""`run_pipeline`: one run of one source, staged, judged and published.

Scheduled jobs, `lawc run` and `lawc backfill` all go through it:

1. `since` defaults to the start of the source's last *published* run (verdict
   `publishable`, not a backfill) minus `overlap_hours`, or `initial_lookback_days` ago,
   so the items of a held or quarantined run are discovered again by the next run;
2. `run_source` runs the collector with a `StagingSink`: what it finds goes to
   `staged_item`, nothing a client reads;
3. `publish_run` asks the verdict provider (W6's default rules unless one is given)
   and publishes only a `publishable` run.

A run that is cancelled is never judged (its verdict stays NULL); its staged rows stay.
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import select

from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Run, RunKind, RunStatus, RunVerdict, Source
from lawc.pipeline.publish import PublishOutcome, publish_run
from lawc.pipeline.staging import StagingSink
from lawc.pipeline.verdicts import VerdictProvider, default_verdict_provider
from lawc.runs.service import RunEnvironment, RunOutcome, run_source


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
    """Where discovery starts: the last published run's start minus the overlap.

    Without a published run (a new source, or none published yet), it is
    `initial_lookback_days` ago. Reads only: it writes nothing.
    """
    schedule = source.config.schedule
    async with env.session_factory() as session:
        last_start = await session.scalar(
            select(Run.started_at)
            .join(Source, Source.id == Run.source_id)
            .where(
                Source.key == source.key,
                Run.status == RunStatus.SUCCEEDED,
                Run.verdict == RunVerdict.PUBLISHABLE,
                Run.kind != RunKind.BACKFILL,
            )
            .order_by(Run.started_at.desc())
            .limit(1)
        )
    if last_start is None:
        return datetime.now(UTC) - timedelta(days=schedule.initial_lookback_days)
    return last_start - timedelta(hours=schedule.overlap_hours)


async def run_pipeline(
    env: RunEnvironment,
    source: RegisteredSource,
    *,
    kind: RunKind = RunKind.MANUAL,
    since: datetime | None = None,
    window: tuple[date, date] | None = None,
    route: str | None = None,
    verdicts: VerdictProvider | None = None,
) -> PipelineOutcome:
    """Run `source` once, stage what it finds, judge the run and publish it if healthy.

    Arguments are `run_source`'s, plus `verdicts`: the provider that judges the run
    (default `default_verdict_provider()`). Raises what `run_source` raises
    (SourceBusyError, ValueError for a bad argument) before anything is judged.
    """
    if since is None and window is None and kind is not RunKind.BACKFILL:
        since = await published_since(env, source)
    run = await run_source(
        env,
        source,
        kind=kind,
        since=since,
        window=window,
        route=route,
        sink=StagingSink(env.session_factory),
    )
    publish = await publish_run(
        env.session_factory,
        run.run_id,
        config=source.config,
        provider=verdicts if verdicts is not None else default_verdict_provider(),
    )
    return PipelineOutcome(run=run, publish=publish)

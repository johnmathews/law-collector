"""Reading a run's volume baseline from earlier runs (docs/health.md §4).

The query runs on the publish transaction's session, inside its savepoint: it only
reads. The comparable runs are the same source's runs that started in the `days` before
this run, succeeded, were judged `publishable`, were not backfills, and started on the
same weekday as this run in the source's schedule timezone. Of the runs of one day only the
last one counts: three runs on one day say nothing about three weeks.
"""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.collectors.source_config import SourceConfig
from lawc.db.models import Run, RunKind, RunStatus, RunVerdict
from lawc.health.known_again import load_known_again
from lawc.health.signals import Baseline
from lawc.pipeline.verdicts import RunFacts
from lawc.runs.service import SHORT


async def load_baseline(
    session: AsyncSession, run: RunFacts, config: SourceConfig, *, days: int
) -> Baseline:
    """The baseline for `run`, and when the source last had a good run."""
    zone = ZoneInfo(config.schedule.timezone)
    this = (
        await session.execute(select(Run.started_at, Run.finished_at).where(Run.id == run.id))
    ).one()
    started_at: datetime = this.started_at
    weekday = started_at.astimezone(zone).weekday()

    earlier = await session.execute(
        select(Run.started_at, Run.discovered_count)
        .where(
            Run.source_id == run.source_id,
            Run.id != run.id,
            Run.status == RunStatus.SUCCEEDED,
            Run.verdict == RunVerdict.PUBLISHABLE,
            Run.kind != RunKind.BACKFILL,
            Run.stats[SHORT].is_(None),  # it got too little: no measure of an ordinary day
            Run.started_at >= started_at - timedelta(days=days),
            Run.started_at < started_at,
        )
        .order_by(Run.started_at)
    )
    by_day = {begun.astimezone(zone).date(): count for begun, count in earlier}
    volumes = tuple(count for day, count in by_day.items() if day.weekday() == weekday)
    last_good_at = await session.scalar(
        select(func.max(Run.finished_at)).where(
            Run.source_id == run.source_id,
            Run.id != run.id,
            Run.verdict == RunVerdict.PUBLISHABLE,
        )
    )
    return Baseline(
        volumes=volumes,
        weekday=weekday,
        days=days,
        last_good_at=last_good_at,
        run_finished_at=this.finished_at,
        known=await load_known_again(session, run, timedelta(hours=config.schedule.overlap_hours)),
    )

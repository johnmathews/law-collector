"""The health evaluator's Prometheus metrics (docs/health.md §7).

The gauges hold each source's *current* state (its latest judged run), which is what the
Grafana alert rules read; the counters count over time, for the dashboard. They differ
from `lawc_pipeline_verdicts_total`, which counts every verdict written, releases
included. One `HealthMetrics` per registry: the process-wide one is `HEALTH_METRICS`,
and tests make their own on a fresh `CollectorRegistry`.
"""

from collections.abc import Iterable, Mapping
from contextlib import suppress
from datetime import datetime

from prometheus_client import REGISTRY, CollectorRegistry, Counter, Gauge
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.db.models import Run, RunVerdict, Source
from lawc.health.checks import Assessment, Finding
from lawc.health.signals import VolumeBasis
from lawc.health.triage import TriageDecision
from lawc.pipeline.verdicts import RunReview


class HealthMetrics:
    """The `lawc_health_*` metrics, registered in `registry`."""

    def __init__(self, registry: CollectorRegistry = REGISTRY) -> None:
        self.registry = registry
        source = ["source"]
        self.verdict = Gauge(
            "lawc_health_run_verdict",
            "1 for the verdict of the source's latest judged run, 0 for the others.",
            ["source", "verdict"],
            registry=registry,
        )
        self.last_run = Gauge(
            "lawc_health_last_run_timestamp_seconds",
            "When the source's latest run was judged (Unix time).",
            source,
            registry=registry,
        )
        self.last_good = Gauge(
            "lawc_health_last_good_run_timestamp_seconds",
            "When the source's latest publishable run finished (Unix time).",
            source,
            registry=registry,
        )
        self.documents = Gauge(
            "lawc_health_run_documents",
            "The volume of the source's latest judged run (documents and withdrawals listed).",
            source,
            registry=registry,
        )
        self.baseline = Gauge(
            "lawc_health_volume_baseline",
            "The baseline median the latest run's volume was compared with.",
            source,
            registry=registry,
        )
        self.changes = Gauge(
            "lawc_health_run_changes",
            "Changed documents plus withdrawals in the source's latest judged run.",
            source,
            registry=registry,
        )
        self.quarantines = Counter(
            "lawc_health_quarantines",
            "Quarantined runs, once per check that caused it.",
            ["source", "check"],
            registry=registry,
        )
        self.actions = Counter(
            "lawc_health_triage_actions",
            "Triage actions decided for judged runs.",
            ["source", "action"],
            registry=registry,
        )

    def record(
        self,
        review: RunReview,
        assessment: Assessment,
        decision: TriageDecision,
        *,
        judged_at: datetime,
        last_good_at: datetime | None,
    ) -> None:
        """Set the gauges and count one judged run."""
        source = review.run.source_key
        verdict = assessment.verdict.verdict
        for name in RunVerdict:
            self.verdict.labels(source, name.value).set(1 if name is verdict else 0)
        self.last_run.labels(source).set(judged_at.timestamp())
        if last_good_at is not None:
            self.last_good.labels(source).set(last_good_at.timestamp())
        volume = assessment.signals.volume
        self.documents.labels(source).set(volume.volume)
        if volume.basis is VolumeBasis.BASELINE and volume.median is not None:
            self.baseline.labels(source).set(volume.median)
        else:
            self._forget_baseline(source)
        self.changes.labels(source).set(review.changes.changed_items)
        if verdict is RunVerdict.QUARANTINED:
            for check in _checks(assessment.causes):
                self.quarantines.labels(source, check).inc()
        for action in decision.actions:
            self.actions.labels(source, action.value).inc()

    def set_last_good(self, last_good: Mapping[str, datetime]) -> None:
        for source, finished_at in last_good.items():
            self.last_good.labels(source).set(finished_at.timestamp())

    def _forget_baseline(self, source: str) -> None:
        with suppress(KeyError):  # never set for this source (older prometheus_client)
            self.baseline.remove(source)


def _checks(causes: Iterable[Finding]) -> list[str]:
    """Each check once, in order (a run with two blank fields counts `null_rate` once)."""
    return list(dict.fromkeys(finding.check.value for finding in causes))


HEALTH_METRICS = HealthMetrics()
"""The process-wide metrics, in the default registry that `/metrics` serves."""


async def last_good_runs(session: AsyncSession, sources: Iterable[str]) -> dict[str, datetime]:
    """When each named source's latest publishable run finished (sources without one: absent)."""
    rows = await session.execute(
        select(Source.key, func.max(Run.finished_at))
        .join(Run, Run.source_id == Source.id)
        .where(Source.key.in_(list(sources)), Run.verdict == RunVerdict.PUBLISHABLE)
        .group_by(Source.key)
    )
    return {key: finished_at for key, finished_at in rows if finished_at is not None}


async def restore_last_good(
    session_factory: async_sessionmaker[AsyncSession],
    sources: Iterable[str],
    metrics: HealthMetrics | None = None,
) -> dict[str, datetime]:
    """Set the last-good gauge of each named source from the database; return what it set.

    The gauges live in the process, so a restarted worker has none until each source is
    judged again. Call this at start with the enabled sources (docs/health.md §7.1).
    """
    async with session_factory() as session:
        found = await last_good_runs(session, sources)
    (metrics or HEALTH_METRICS).set_last_good(found)
    return found

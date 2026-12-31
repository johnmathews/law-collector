"""The health evaluator's Prometheus metrics (docs/health.md §7).

The gauges hold each source's *current* state (its latest judged run), which is what the
Grafana alert rules read; the counters count over time, for the dashboard. They differ
from `lawc_pipeline_verdicts_total`, which counts every verdict written, releases
included. One `HealthMetrics` per registry: the process-wide one is `HEALTH_METRICS`,
and tests make their own on a fresh `CollectorRegistry`.

Every value is set from a verdict the pipeline has already stored (`record_outcome`,
`record_release`, called after the publish transaction commits), so the verdict gauge
and the last-good gauge never show what the database does not hold. The worker also sets
both from the database, at start and every 30 seconds (`restore_last_good`,
`restore_verdicts`): `lawc release` runs in a process of its own (W65).
"""

from collections.abc import Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime

from prometheus_client import REGISTRY, CollectorRegistry, Counter, Gauge
from sqlalchemy import Subquery, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.db.models import Run, RunVerdict, Source
from lawc.health.checks import Assessment, Finding
from lawc.health.reasons import web_pages
from lawc.health.signals import VolumeBasis
from lawc.health.triage import TriageDecision
from lawc.pipeline.publish import FailedClosed, PublishOutcome
from lawc.pipeline.verdicts import RunReview, RunScreening

LAST_GOOD = "lawc_health_last_good_run_timestamp_seconds"


@dataclass(frozen=True, slots=True)
class Judgement:
    """What the evaluator measured and decided about a run, kept until its verdict is stored.

    `last_good_at` is when the source's latest publishable run other than this one
    finished, read from the database (`load_baseline`), as `last_good_runs` reads it.
    `review` is a `RunReview` unless the run was rejected before it was applied.
    """

    review: RunScreening
    assessment: Assessment
    decision: TriageDecision
    last_good_at: datetime | None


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
            LAST_GOOD,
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
        self.web_pages = Gauge(
            "lawc_health_run_web_pages",
            "Web pages that came in place of a document or a list in the latest judged run.",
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
        self._shown: dict[str, int] = {}  # per source, the run the verdict gauge shows

    def record_outcome(
        self,
        outcome: PublishOutcome,
        *,
        judged_at: datetime,
        finished_at: datetime | None,
        judgement: Judgement | None = None,
        failed_closed: FailedClosed | None = None,
    ) -> None:
        """Set the gauges from a verdict `publish_run` has stored, and count it.

        - The verdict gauge shows `outcome.verdict`, unless it shows a newer run already (a
          dead run can be judged after its retry); `last_run` moves to `judged_at`.
        - The last-good gauge moves forward only: to the latest good run the database
          knew (`judgement.last_good_at`), and to `finished_at` if this run was published.
        - The volume, baseline and changes gauges show what the evaluator measured
          (`judgement`); without one (it was never asked) they keep the last measured run.
          A run rejected before it was applied has no changes to show, so the changes
          gauge drops the source until its next run that was applied.
        - A quarantined run counts once per cause: `failed_closed` when the pipeline
          quarantined it, else each check that decided it. Triage actions count only
          when the evaluator's own verdict was stored.
        """
        source = outcome.source_key
        self._show_unless_older(source, outcome.run_id, outcome.verdict)
        self.last_run.labels(source).set(judged_at.timestamp())
        if judgement is not None:
            self._advance_last_good(source, judgement.last_good_at)
            self._record_signals(judgement)
        if outcome.published:
            self._advance_last_good(source, finished_at)
        if outcome.verdict is RunVerdict.QUARANTINED:
            checks: list[str]
            if failed_closed is not None:
                checks = [failed_closed]
            elif judgement is not None:
                checks = _checks(judgement.assessment.causes)
            else:
                checks = []  # another provider's verdict: its cause is not known here
            for check in checks:
                self.quarantines.labels(source, check).inc()
        if judgement is not None and failed_closed is None:
            for action in judgement.decision.actions:
                self.actions.labels(source, action.value).inc()

    def record_release(self, outcome: PublishOutcome, *, finished_at: datetime | None) -> None:
        """Record a held run that `release_run` has published.

        The last-good gauge moves forward to the run's finish. The verdict gauge shows
        `publishable` only if it showed this run: when a newer run has been judged since,
        it keeps that run's verdict. Releasing is not judging, so `last_run` stays.
        """
        source = outcome.source_key
        if outcome.published:
            self._advance_last_good(source, finished_at)
        if self._shown.get(source) == outcome.run_id:
            self._show(source, outcome.run_id, outcome.verdict)

    def set_last_good(self, last_good: Mapping[str, datetime]) -> None:
        """Move the last-good gauge of each source forward to what the database has."""
        for source, finished_at in last_good.items():
            self._advance_last_good(source, finished_at)

    def set_verdicts(self, verdicts: Mapping[str, tuple[int, RunVerdict]]) -> None:
        """Show each source's latest stored verdict, `{source: (run id, verdict)}`. The run
        is remembered, so releasing it later shows `publishable`. A reading that is older
        than the run shown changes nothing: that run was judged while it was under way."""
        for source, (run_id, verdict) in verdicts.items():
            self._show_unless_older(source, run_id, verdict)

    def set_web_pages(self, counts: Mapping[str, int]) -> None:
        """Show how many web pages each source's latest judged run met."""
        for source, count in counts.items():
            self.web_pages.labels(source).set(count)

    def _show_unless_older(self, source: str, run_id: int, verdict: RunVerdict) -> None:
        if run_id >= self._shown.get(source, run_id):
            self._show(source, run_id, verdict)

    def _show(self, source: str, run_id: int, verdict: RunVerdict) -> None:
        for name in RunVerdict:
            self.verdict.labels(source, name.value).set(1 if name is verdict else 0)
        self._shown[source] = run_id

    def _advance_last_good(self, source: str, finished_at: datetime | None) -> None:
        if finished_at is None:
            return
        current = self.registry.get_sample_value(LAST_GOOD, {"source": source})
        if current is None or finished_at.timestamp() > current:
            self.last_good.labels(source).set(finished_at.timestamp())

    def _record_signals(self, judgement: Judgement) -> None:
        source = judgement.review.run.source_key
        volume = judgement.assessment.signals.volume
        self.documents.labels(source).set(volume.volume)
        if volume.basis is VolumeBasis.BASELINE and volume.median is not None:
            self.baseline.labels(source).set(volume.median)
        else:
            _forget(self.baseline, source)
        if isinstance(judgement.review, RunReview):
            self.changes.labels(source).set(judgement.review.changes.changed_items)
        else:
            _forget(self.changes, source)


def _forget(gauge: Gauge, source: str) -> None:
    """Drop the source's series: it has no value for the latest run."""
    with suppress(KeyError):  # never set for this source (older prometheus_client)
        gauge.remove(source)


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


def _latest_judged() -> Subquery:
    return (
        select(Run.source_id, func.max(Run.id).label("run_id"))
        .where(Run.verdict.is_not(None))
        .group_by(Run.source_id)
        .subquery()
    )


async def latest_web_pages(session: AsyncSession, sources: Iterable[str]) -> dict[str, int]:
    """How many web pages each named source's latest judged run met (`reasons.web_pages`)."""
    latest = _latest_judged()
    rows = await session.execute(
        select(
            Source.key,
            Run.stats["failed_documents"],
            Run.stats["look_back"]["failed_documents"],
            Run.error,
        )
        .join(latest, latest.c.source_id == Source.id)
        .join(Run, Run.id == latest.c.run_id)
        .where(Source.key.in_(list(sources)))
    )
    return {
        key: web_pages(
            {"failed_documents": named, "look_back": {"failed_documents": late_named}}, error
        )
        for key, named, late_named, error in rows
    }


async def latest_verdicts(
    session: AsyncSession, sources: Iterable[str]
) -> dict[str, tuple[int, RunVerdict]]:
    """Each named source's latest judged run, `{source: (run id, verdict)}`: the run with
    the highest id whose verdict is stored, of any kind (sources without one: absent).

    Runs of one source are serialised by its lock, so the highest id is normally the
    run judged last. The exception is the dead-publish recovery (`recover_task`): the
    stalled run job's retry, a newer run, can be judged before `republish_run` judges the
    dead, older run. Then the newer run's verdict is shown, which is what the newest data
    says. A failed run counts: the pipeline stores it `quarantined`.
    """
    latest = _latest_judged()
    rows = await session.execute(
        select(Source.key, Run.id, Run.verdict)
        .join(latest, latest.c.source_id == Source.id)
        .join(Run, Run.id == latest.c.run_id)
        .where(Source.key.in_(list(sources)))
    )
    return {key: (run_id, verdict) for key, run_id, verdict in rows if verdict is not None}


async def restore_verdicts(
    session_factory: async_sessionmaker[AsyncSession],
    sources: Iterable[str],
    metrics: HealthMetrics | None = None,
) -> dict[str, tuple[int, RunVerdict]]:
    """Set the verdict gauge of each named source from the database; return what it set. The
    gauge of its web pages, which is set nowhere else, goes with it.

    The quarantine, held and blocked alerts read this gauge. It lives in the process, so
    without this a restart (every deploy) drops a firing alert's series and Grafana
    resolves it until the source is judged again. Call this at start with the enabled
    sources, next to `restore_last_good` (docs/health.md §7.1). The volume, baseline and
    changes gauges are not restored: they are what the evaluator measured, which is not
    stored, so they stay absent until the next judged run.
    """
    async with session_factory() as session:
        found = await latest_verdicts(session, sources)
        pages = await latest_web_pages(session, sources)
    metrics = metrics or HEALTH_METRICS
    metrics.set_verdicts(found)
    metrics.set_web_pages(pages)
    return found

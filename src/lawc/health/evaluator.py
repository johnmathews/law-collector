"""`HealthEvaluator`: the verdict provider `lawc.pipeline.default_verdict_provider()` returns.

The pipeline asks it up to twice about a run: `screen`, before the run is applied, rejects
a run whose own statistics are enough (blocked, failed, or a failed health check); `judge`
decides about every other run, with its change summary. Each reads the baseline
(`load_baseline`, on the publish session) and applies the checks (`lawc.health.checks`).
Whichever decides triages the run, logs the decision and hands it to the `on_triage`
hook, so that happens once. It does not catch errors: a failure here makes the
pipeline quarantine the run (fail closed).

It sets no metric while judging. The pipeline stores the verdict, commits, and only then
calls `record_judged` (or `record_released` for `lawc release`), which sets the
`lawc_health_*` metrics from the verdict actually stored: the evaluator's, or the
`quarantined` of a run the pipeline failed closed. docs/health.md describes the whole.
"""

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Self

from lawc.config import Settings
from lawc.health.baseline import load_baseline
from lawc.health.checks import Assessment, assess, screen
from lawc.health.metrics import HEALTH_METRICS, HealthMetrics, Judgement
from lawc.health.signals import Baseline
from lawc.health.thresholds import HealthThresholds
from lawc.health.triage import TriageDecision, triage
from lawc.pipeline.publish import FailedClosed, PublishOutcome
from lawc.pipeline.verdicts import RunReview, RunScreening, Verdict, VerdictProvider

log = logging.getLogger("lawc.health")

TriageHook = Callable[[TriageDecision], Awaitable[None]]
"""Receives each triage decision, inside the publish transaction (docs/health.md §6)."""

PENDING_LIMIT = 1024
"""Judgements kept for runs whose verdict was never stored (their transaction failed)."""


def _now() -> datetime:
    return datetime.now(UTC)


class HealthEvaluator:
    """W10's verdict provider: health checks against a 28-day baseline, plus W6's rules.

    - `thresholds`: when checks fail (default: the code's defaults; `from_settings`
      reads `LAWC_HEALTH_*`).
    - `metrics`: where to record (default: the process-wide `HEALTH_METRICS`).
    - `on_triage`: an async callable given each decision (W12's incidents). It runs in
      the publish transaction, before the verdict is written: queue work, never commit.
      If it raises, the run is stored `quarantined` (docs/health.md §6).
    - `clock`: when a run counts as judged, for `lawc_health_last_run_timestamp_seconds`.

    The one that decides keeps what it measured for the run (a `Judgement`) until the
    pipeline calls `record_outcome` with the stored verdict.
    """

    def __init__(
        self,
        thresholds: HealthThresholds | None = None,
        *,
        metrics: HealthMetrics | None = None,
        on_triage: TriageHook | None = None,
        clock: Callable[[], datetime] = _now,
    ) -> None:
        self.thresholds = thresholds or HealthThresholds()
        self.metrics = metrics or HEALTH_METRICS
        self.on_triage = on_triage
        self.clock = clock
        self._pending: dict[int, Judgement] = {}

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> Self:
        """An evaluator with the thresholds the settings configure."""
        return cls(HealthThresholds.from_settings(settings))

    async def screen(self, screening: RunScreening) -> Verdict | None:
        """The verdict on a run that needs no change summary to be rejected, else None.

        Raises as `judge` does.
        """
        baseline = await self._baseline(screening)
        assessment = screen(screening, baseline, self.thresholds)
        if assessment is None:
            return None
        return await self._decide(screening, assessment, baseline)

    async def judge(self, review: RunReview) -> Verdict:
        """The run's verdict. Raises on a database error: the pipeline then quarantines it."""
        baseline = await self._baseline(review)
        return await self._decide(review, assess(review, baseline, self.thresholds), baseline)

    async def _baseline(self, review: RunScreening) -> Baseline:
        return await load_baseline(
            review.session, review.run, review.config, days=self.thresholds.baseline_days
        )

    async def _decide(
        self, review: RunScreening, assessment: Assessment, baseline: Baseline
    ) -> Verdict:
        """Triage a decided run, keep what was measured, log it and call the hook."""
        decision = triage(assessment, review)
        self._keep(Judgement(review, assessment, decision, baseline.last_good_at))
        volume = assessment.signals.volume
        log.info(
            "health triage: %s",
            decision.verdict.value,
            extra={
                "source": decision.source_key,
                "run_id": decision.run_id,
                "verdict": decision.verdict.value,
                "actions": [action.value for action in decision.actions],
                "checks": [check.value for check in decision.checks],
                "route": decision.route,
                "transient": decision.transient,
                "volume": volume.volume,
                "volume_basis": volume.basis.value,
                "volume_median": volume.median,
                "volume_score": volume.score,
            },
        )
        if self.on_triage is not None:
            await self.on_triage(decision)
        return assessment.verdict

    def record_outcome(
        self,
        outcome: PublishOutcome,
        *,
        finished_at: datetime | None,
        failed_closed: FailedClosed | None = None,
    ) -> None:
        """Set the metrics from the verdict the pipeline stored for a run this evaluator saw.

        With what `screen` or `judge` measured, if one got that far
        (`HealthMetrics.record_outcome`).
        """
        self.metrics.record_outcome(
            outcome,
            judged_at=self.clock(),
            finished_at=finished_at,
            judgement=self._pending.pop(outcome.run_id, None),
            failed_closed=failed_closed,
        )

    def _keep(self, judgement: Judgement) -> None:
        if len(self._pending) >= PENDING_LIMIT:  # left by transactions that failed
            self._pending.pop(next(iter(self._pending)))
        self._pending[judgement.review.run.id] = judgement


def record_judged(
    outcome: PublishOutcome,
    *,
    finished_at: datetime | None,
    provider: VerdictProvider,
    failed_closed: FailedClosed | None = None,
) -> None:
    """Set the health metrics from a verdict `publish_run` has stored and committed.

    A `HealthEvaluator` records into its own metrics, with what it measured; any other
    provider's verdict goes to `HEALTH_METRICS`, which then shows the verdict and the
    last good run but counts no check for a quarantine it did not decide.
    """
    if isinstance(provider, HealthEvaluator):
        provider.record_outcome(outcome, finished_at=finished_at, failed_closed=failed_closed)
        return
    HEALTH_METRICS.record_outcome(
        outcome, judged_at=_now(), finished_at=finished_at, failed_closed=failed_closed
    )


def record_released(outcome: PublishOutcome, *, finished_at: datetime | None) -> None:
    """Set the health metrics after `release_run` has published a held run (`HEALTH_METRICS`)."""
    HEALTH_METRICS.record_release(outcome, finished_at=finished_at)

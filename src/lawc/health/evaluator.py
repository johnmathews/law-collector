"""`HealthEvaluator`: the verdict provider `lawc.pipeline.default_verdict_provider()` returns.

For each run it reads the baseline (`load_baseline`, on the publish session), assesses
the run (`assess`: W10's checks composed with W6's rules), triages it, updates the
`lawc_health_*` metrics, logs the decision and hands it to the `on_triage` hook. It
does not catch errors: a failure here makes the pipeline quarantine the run (fail
closed). docs/health.md describes the whole.
"""

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Self

from lawc.config import Settings
from lawc.db.models import RunVerdict
from lawc.health.baseline import load_baseline
from lawc.health.checks import assess
from lawc.health.metrics import HEALTH_METRICS, HealthMetrics
from lawc.health.thresholds import HealthThresholds
from lawc.health.triage import TriageDecision, triage
from lawc.pipeline.verdicts import RunReview, Verdict

log = logging.getLogger("lawc.health")

TriageHook = Callable[[TriageDecision], Awaitable[None]]
"""Receives each triage decision, inside the publish transaction (docs/health.md §6)."""


def _now() -> datetime:
    return datetime.now(UTC)


class HealthEvaluator:
    """W10's verdict provider: health checks against a 28-day baseline, plus W6's rules.

    - `thresholds`: when checks fail (default: the code's defaults; `from_settings`
      reads `LAWC_HEALTH_*`).
    - `metrics`: where to record (default: the process-wide `HEALTH_METRICS`).
    - `on_triage`: an async callable given each decision (W12's incidents). It runs in
      the publish transaction, before the verdict is written: queue work, never commit.
    - `clock`: when a run counts as judged, for `lawc_health_last_run_timestamp_seconds`.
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

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> Self:
        """An evaluator with the thresholds the settings configure."""
        return cls(HealthThresholds.from_settings(settings))

    async def judge(self, review: RunReview) -> Verdict:
        """The run's verdict. Raises on a database error: the pipeline then quarantines it."""
        baseline = await load_baseline(
            review.session, review.run, review.config, days=self.thresholds.baseline_days
        )
        assessment = assess(review, baseline, self.thresholds)
        decision = triage(assessment, review)
        last_good = baseline.last_good_at
        if assessment.verdict.verdict is RunVerdict.PUBLISHABLE and baseline.run_finished_at:
            last_good = max(filter(None, (last_good, baseline.run_finished_at)))
        self.metrics.record(
            review, assessment, decision, judged_at=self.clock(), last_good_at=last_good
        )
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

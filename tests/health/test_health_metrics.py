"""The health metrics: what one stored verdict sets, on a registry private to the test."""

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from prometheus_client import CollectorRegistry

from lawc.db.models import RunStatus, RunVerdict
from lawc.health import Baseline, HealthMetrics, Judgement, assess, triage
from lawc.pipeline import PublishOutcome
from lawc.pipeline.verdicts import ChangeSummary, RunReview

if TYPE_CHECKING:
    from tests.health.conftest import MakeReview, MakeStats

BASELINE = Baseline(volumes=(100, 98, 102, 100), weekday=0)
JUDGED = datetime(2026, 12, 14, 5, 0, tzinfo=UTC)
GOOD = datetime(2026, 12, 13, 4, 40, tzinfo=UTC)  # the previous good run, per the database
FINISHED = datetime(2026, 12, 14, 4, 40, tzinfo=UTC)  # when the judged run finished
LAST_GOOD = "lawc_health_last_good_run_timestamp_seconds"


def _value(registry: CollectorRegistry, name: str, **labels: str) -> float | None:
    return registry.get_sample_value(name, labels)


def _outcome(verdict: RunVerdict, run_id: int = 42) -> PublishOutcome:
    return PublishOutcome(
        run_id=run_id,
        source_key="toy_source",
        verdict=verdict,
        reason="stored",
        published=verdict is RunVerdict.PUBLISHABLE,
        changes=ChangeSummary(),
        events=0,
    )


def _record(
    metrics: HealthMetrics,
    review: RunReview,
    baseline: Baseline = BASELINE,
    last_good_at: datetime | None = GOOD,
) -> None:
    """Record the evaluator's verdict on `review` as stored, as `publish_run` does."""
    assessment = assess(review, baseline)
    judgement = Judgement(review, assessment, triage(assessment, review), last_good_at)
    metrics.record_outcome(
        _outcome(assessment.verdict.verdict, review.run.id),
        judged_at=JUDGED,
        finished_at=FINISHED,
        judgement=judgement,
    )


def _shows(registry: CollectorRegistry) -> list[str]:
    labels = {"source": "toy_source"}
    return [
        verdict.value
        for verdict in RunVerdict
        if _value(registry, "lawc_health_run_verdict", verdict=verdict.value, **labels) == 1
    ]


def test_a_publishable_run_sets_the_state_gauges(
    make_review: "MakeReview", registry: CollectorRegistry, health_metrics: HealthMetrics
) -> None:
    _record(health_metrics, make_review(volume=120, changed=7))
    source = {"source": "toy_source"}
    for verdict, expected in [
        ("publishable", 1.0),
        ("quarantined", 0.0),
        ("blocked", 0.0),
        ("held", 0.0),
    ]:
        assert _value(registry, "lawc_health_run_verdict", verdict=verdict, **source) == expected
    assert (
        _value(registry, "lawc_health_last_run_timestamp_seconds", **source) == JUDGED.timestamp()
    )
    # Published: the last good run is this one.
    assert _value(registry, LAST_GOOD, **source) == FINISHED.timestamp()
    assert _value(registry, "lawc_health_run_documents", **source) == 120
    assert _value(registry, "lawc_health_volume_baseline", **source) == 100
    assert _value(registry, "lawc_health_run_changes", **source) == 7
    assert _value(registry, "lawc_health_quarantines_total", check="volume", **source) is None


def test_a_quarantined_run_counts_each_failed_check_and_its_actions(
    make_review: "MakeReview",
    make_stats: "MakeStats",
    registry: CollectorRegistry,
    health_metrics: HealthMetrics,
) -> None:
    stats = make_stats(documents=50, blank={"expression.title": 50})
    _record(health_metrics, make_review(volume=50, volume_min=60, stats=stats))
    source = {"source": "toy_source"}
    assert _value(registry, "lawc_health_run_verdict", verdict="quarantined", **source) == 1
    assert _value(registry, "lawc_health_run_verdict", verdict="publishable", **source) == 0
    for check in ("volume", "null_rate"):
        assert _value(registry, "lawc_health_quarantines_total", check=check, **source) == 1
    for action in ("quarantine", "try_fallback_route", "open_incident"):
        assert _value(registry, "lawc_health_triage_actions_total", action=action, **source) == 1

    # The next run is fine: the verdict gauge moves, the counters stay.
    _record(health_metrics, make_review())
    assert _value(registry, "lawc_health_run_verdict", verdict="quarantined", **source) == 0
    assert _value(registry, "lawc_health_run_verdict", verdict="publishable", **source) == 1
    assert _value(registry, "lawc_health_quarantines_total", check="volume", **source) == 1


def test_a_failed_run_counts_as_a_completion_quarantine(
    make_review: "MakeReview", registry: CollectorRegistry, health_metrics: HealthMetrics
) -> None:
    _record(health_metrics, make_review(status=RunStatus.FAILED, error="boom"))
    labels = {"source": "toy_source", "check": "completion"}
    assert _value(registry, "lawc_health_quarantines_total", **labels) == 1


def test_the_baseline_gauge_is_absent_while_the_band_applies(
    make_review: "MakeReview", registry: CollectorRegistry, health_metrics: HealthMetrics
) -> None:
    _record(health_metrics, make_review())
    assert _value(registry, "lawc_health_volume_baseline", source="toy_source") == 100
    _record(health_metrics, make_review(), Baseline(volumes=(), weekday=0))
    assert _value(registry, "lawc_health_volume_baseline", source="toy_source") is None
    _record(health_metrics, make_review(), Baseline(volumes=(), weekday=0))  # still absent


def test_without_a_good_run_the_last_good_gauge_is_left_alone(
    make_review: "MakeReview", registry: CollectorRegistry, health_metrics: HealthMetrics
) -> None:
    _record(health_metrics, make_review(status=RunStatus.FAILED, error="boom"), last_good_at=None)
    assert _value(registry, LAST_GOOD, source="toy_source") is None


def test_a_run_that_is_not_published_shows_the_last_good_run_the_database_knows(
    make_review: "MakeReview", registry: CollectorRegistry, health_metrics: HealthMetrics
) -> None:
    # A run published elsewhere (`lawc release` in another process) shows up here.
    _record(health_metrics, make_review(status=RunStatus.FAILED, error="boom"))
    assert _value(registry, LAST_GOOD, source="toy_source") == GOOD.timestamp()


def test_the_last_good_gauge_never_moves_back(
    make_review: "MakeReview", registry: CollectorRegistry, health_metrics: HealthMetrics
) -> None:
    _record(health_metrics, make_review())
    _record(
        health_metrics,
        make_review(status=RunStatus.FAILED, error="boom"),
        last_good_at=GOOD - timedelta(days=3),
    )
    assert _value(registry, LAST_GOOD, source="toy_source") == FINISHED.timestamp()


def test_a_run_the_pipeline_failed_closed_counts_that_cause_alone(
    make_review: "MakeReview", registry: CollectorRegistry, health_metrics: HealthMetrics
) -> None:
    # The evaluator found the run quarantined, then its hook raised: one cause, no actions.
    review = make_review(status=RunStatus.FAILED, error="boom")
    assessment = assess(review, BASELINE)
    health_metrics.record_outcome(
        _outcome(RunVerdict.QUARANTINED),
        judged_at=JUDGED,
        finished_at=FINISHED,
        judgement=Judgement(review, assessment, triage(assessment, review), GOOD),
        failed_closed="provider_error",
    )
    labels = {"source": "toy_source"}
    assert _shows(registry) == ["quarantined"]
    assert _value(registry, "lawc_health_quarantines_total", check="provider_error", **labels) == 1
    assert _value(registry, "lawc_health_quarantines_total", check="completion", **labels) is None
    assert _value(registry, "lawc_health_triage_actions_total", action="quarantine", **labels) is (
        None
    )


def test_without_a_judgement_only_the_verdict_and_its_cause_move(
    make_review: "MakeReview", registry: CollectorRegistry, health_metrics: HealthMetrics
) -> None:
    # An apply failure: the evaluator was never asked, so what it measured last stays.
    _record(health_metrics, make_review(volume=120, changed=7))
    health_metrics.record_outcome(
        _outcome(RunVerdict.QUARANTINED, run_id=43),
        judged_at=JUDGED + timedelta(days=1),
        finished_at=FINISHED + timedelta(days=1),
        failed_closed="apply",
    )
    labels = {"source": "toy_source"}
    assert _shows(registry) == ["quarantined"]
    assert _value(registry, "lawc_health_last_run_timestamp_seconds", **labels) == (
        (JUDGED + timedelta(days=1)).timestamp()
    )
    assert _value(registry, LAST_GOOD, **labels) == FINISHED.timestamp()
    assert _value(registry, "lawc_health_run_documents", **labels) == 120
    assert _value(registry, "lawc_health_run_changes", **labels) == 7
    assert _value(registry, "lawc_health_quarantines_total", check="apply", **labels) == 1


def test_another_providers_quarantine_counts_no_check(
    registry: CollectorRegistry, health_metrics: HealthMetrics
) -> None:
    health_metrics.record_outcome(
        _outcome(RunVerdict.QUARANTINED), judged_at=JUDGED, finished_at=FINISHED
    )
    assert _shows(registry) == ["quarantined"]
    assert not [
        sample
        for metric in registry.collect()
        if metric.name == "lawc_health_quarantines"
        for sample in metric.samples
    ]


def test_a_release_moves_the_verdict_only_for_the_run_it_shows(
    registry: CollectorRegistry, health_metrics: HealthMetrics
) -> None:
    held = _outcome(RunVerdict.HELD, run_id=42)
    health_metrics.record_outcome(held, judged_at=JUDGED, finished_at=FINISHED)
    released = _outcome(RunVerdict.PUBLISHABLE, run_id=42)
    health_metrics.record_release(released, finished_at=FINISHED)
    assert _shows(registry) == ["publishable"]
    assert _value(registry, LAST_GOOD, source="toy_source") == FINISHED.timestamp()
    # Releasing is not judging.
    assert _value(registry, "lawc_health_last_run_timestamp_seconds", source="toy_source") == (
        JUDGED.timestamp()
    )

    # A newer run is quarantined; releasing an older held run leaves its verdict shown.
    later = FINISHED + timedelta(days=1)
    health_metrics.record_outcome(
        _outcome(RunVerdict.QUARANTINED, run_id=44), judged_at=JUDGED, finished_at=later
    )
    health_metrics.record_release(_outcome(RunVerdict.PUBLISHABLE, run_id=43), finished_at=later)
    assert _shows(registry) == ["quarantined"]
    assert _value(registry, LAST_GOOD, source="toy_source") == later.timestamp()


def test_a_release_in_a_process_that_judged_nothing_sets_no_verdict(
    registry: CollectorRegistry, health_metrics: HealthMetrics
) -> None:
    health_metrics.record_release(_outcome(RunVerdict.PUBLISHABLE), finished_at=FINISHED)
    assert _shows(registry) == []
    assert _value(registry, LAST_GOOD, source="toy_source") == FINISHED.timestamp()


def test_the_default_metrics_live_in_the_global_registry() -> None:
    from prometheus_client import REGISTRY

    from lawc.health import HEALTH_METRICS

    assert HEALTH_METRICS.registry is REGISTRY

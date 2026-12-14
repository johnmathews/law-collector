"""The health metrics: what one judged run sets, on a registry private to the test."""

from datetime import UTC, datetime
from typing import TYPE_CHECKING

from prometheus_client import CollectorRegistry

from lawc.db.models import RunStatus
from lawc.health import Baseline, HealthMetrics, assess, triage
from lawc.pipeline.verdicts import RunReview

if TYPE_CHECKING:
    from tests.health.conftest import MakeReview, MakeStats

BASELINE = Baseline(volumes=(100, 98, 102, 100), weekday=0)
JUDGED = datetime(2026, 12, 14, 5, 0, tzinfo=UTC)
GOOD = datetime(2026, 12, 13, 4, 40, tzinfo=UTC)


def _value(registry: CollectorRegistry, name: str, **labels: str) -> float | None:
    return registry.get_sample_value(name, labels)


def _record(metrics: HealthMetrics, review: RunReview, baseline: Baseline = BASELINE) -> None:
    assessment = assess(review, baseline)
    decision = triage(assessment, review)
    metrics.record(review, assessment, decision, judged_at=JUDGED, last_good_at=GOOD)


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
    assert _value(registry, "lawc_health_last_good_run_timestamp_seconds", **source) == (
        GOOD.timestamp()
    )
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
    _record(health_metrics, make_review(volume=50, stats=stats))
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
    review = make_review(status=RunStatus.FAILED, error="boom")
    assessment = assess(review, BASELINE)
    health_metrics.record(
        review, assessment, triage(assessment, review), judged_at=JUDGED, last_good_at=None
    )
    assert _value(registry, "lawc_health_last_good_run_timestamp_seconds", source="toy_source") is (
        None
    )


def test_the_default_metrics_live_in_the_global_registry() -> None:
    from prometheus_client import REGISTRY

    from lawc.health import HEALTH_METRICS

    assert HEALTH_METRICS.registry is REGISTRY

"""Signals: what the evaluator measures from a run's row and statistics. Pure, no database."""

from typing import TYPE_CHECKING

import pytest

from lawc.db.models import RunKind
from lawc.health import Baseline, HealthThresholds, VolumeBasis, measure
from lawc.health.signals import mad, median, volume_signal

if TYPE_CHECKING:
    from tests.health.conftest import MakeReview, MakeStats

STEADY = Baseline(volumes=(100, 100, 100, 100), weekday=0)


def test_median_and_mad() -> None:
    assert median([3, 1, 2]) == 2
    assert median([1, 2, 3, 4]) == 2.5
    assert mad([40, 100, 160, 100]) == 30
    assert mad([100, 100, 100]) == 0


def test_a_constant_history_has_a_floor_under_its_scale() -> None:
    # MAD is 0: without the floor (10% of the median), any dip would score -infinity.
    halved = volume_signal(50, RunKind.SCHEDULED, STEADY, band=(0, 1000), min_runs=3)
    assert halved.basis is VolumeBasis.BASELINE
    assert (halved.median, halved.mad, halved.scale) == (100, 0, 10)
    assert halved.score == pytest.approx(-5)
    dip = volume_signal(95, RunKind.SCHEDULED, STEADY, band=(0, 1000), min_runs=3)
    assert dip.score == pytest.approx(-0.5)


def test_a_small_median_still_scales_by_at_least_one_document() -> None:
    small = Baseline(volumes=(2, 2, 2), weekday=0)
    signal = volume_signal(0, RunKind.SCHEDULED, small, band=(0, 10), min_runs=3)
    assert signal.scale == 1
    assert signal.score == pytest.approx(-2)


def test_a_noisy_history_scales_by_its_mad() -> None:
    noisy = Baseline(volumes=(40, 100, 160, 100), weekday=0)
    signal = volume_signal(50, RunKind.SCHEDULED, noisy, band=(0, 1000), min_runs=3)
    assert signal.scale == pytest.approx(1.4826 * 30)
    assert signal.score == pytest.approx(-50 / (1.4826 * 30))


def test_too_few_runs_fall_back_to_the_band_and_backfills_are_skipped() -> None:
    thin = Baseline(volumes=(100, 100), weekday=0)
    band = volume_signal(40, RunKind.SCHEDULED, thin, band=(50, 500), min_runs=3)
    assert band.basis is VolumeBasis.BAND
    assert (band.samples, band.median, band.score) == (2, None, None)
    backfill = volume_signal(1, RunKind.BACKFILL, STEADY, band=(50, 500), min_runs=3)
    assert backfill.basis is VolumeBasis.SKIPPED


def test_null_rates_come_from_the_required_field_counts(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    stats = make_stats(documents=10, blank={"expression.title": 3})
    signals = measure(make_review(volume=10, stats=stats), STEADY, HealthThresholds())
    rates = {field.path: (field.blank, field.total, field.rate) for field in signals.fields}
    assert rates == {
        "expression.title": (3, 10, pytest.approx(0.3)),
        "provisions": (0, 10, 0.0),
        "provisions.text": (0, 50, 0.0),
    }


def test_a_field_with_no_values_has_no_rate(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    signals = measure(
        make_review(volume=0, stats=make_stats(documents=0)), STEADY, HealthThresholds()
    )
    assert {field.rate for field in signals.fields} == {None}


def test_failure_rates_and_the_status_mix(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    stats = make_stats(
        documents=90,
        outcomes={"ok": 92, "not_modified": 3, "error": 4, "throttled": 1, "not_found": 2},
        failures={"parse": 3, "invalid_document": 1, "fetch": 7, "hash_mismatch": 1},
    )
    review = make_review(volume=102, fetched=94, parsed=90, failed=12, stats=stats)
    signals = measure(review, STEADY, HealthThresholds())
    assert (signals.parse_failures, signals.parse_attempts) == (4, 94)
    assert signals.parse_failure_rate == pytest.approx(4 / 94)
    assert (signals.fetch_failures, signals.fetch_attempts) == (8, 102)
    assert signals.fetch_failure_rate == pytest.approx(8 / 102)
    assert (signals.transient_outcomes, signals.persistent_outcomes) == (5, 2)
    assert (signals.integrity_failures, signals.blocked) == (1, 0)


def test_schema_drift_and_the_changed_share_are_read(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    review = make_review(stats=make_stats(schema_drift={"toy-3": 4}), changed=50)
    signals = measure(review, STEADY, HealthThresholds())
    assert signals.schema_drift == {"toy-3": 4}
    assert signals.changed_share == pytest.approx(0.05)


def test_missing_statistics_read_as_nothing_happened(make_review: "MakeReview") -> None:
    # A run row written before W5's statistics, or by a test harness.
    signals = measure(make_review(volume=0, stats={}), STEADY, HealthThresholds())
    assert signals.fields == ()
    assert (signals.parse_failure_rate, signals.fetch_failure_rate, signals.blocked) == (0, 0, 0)
    assert signals.outcomes == {}
    assert signals.schema_drift == {}

"""The thresholds come from the `LAWC_HEALTH_*` settings, whose defaults match the code's."""

import pytest
from pydantic import ValidationError

from lawc.config import Settings
from lawc.health import HealthEvaluator, HealthThresholds
from lawc.pipeline import VerdictProvider


def test_the_settings_defaults_are_the_thresholds_defaults() -> None:
    assert HealthThresholds.from_settings(Settings(_env_file=None)) == HealthThresholds()
    assert HealthThresholds() == HealthThresholds(
        baseline_days=28,
        baseline_min_runs=3,
        volume_z=3.5,
        known_again_due_min=20,
        known_again_ratio_min=0.8,
        start_days_max=7,
        null_rate_max=0.2,
        parse_failure_rate_max=0.05,
        fetch_failure_rate_max=0.2,
    )


def test_a_threshold_is_set_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAWC_HEALTH_NULL_RATE_MAX", "0.5")
    monkeypatch.setenv("LAWC_HEALTH_BASELINE_MIN_RUNS", "4")
    evaluator = HealthEvaluator.from_settings()
    assert isinstance(evaluator, VerdictProvider)
    assert evaluator.thresholds.null_rate_max == 0.5
    assert evaluator.thresholds.baseline_min_runs == 4


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("LAWC_HEALTH_KNOWN_AGAIN_RATIO_MIN", "1.5"),
        ("LAWC_HEALTH_KNOWN_AGAIN_DUE_MIN", "0"),
        ("LAWC_HEALTH_START_DAYS_MAX", "0"),
        ("LAWC_HEALTH_VOLUME_Z", "0"),
        ("LAWC_HEALTH_BASELINE_DAYS", "0"),
        ("LAWC_HEALTH_NULL_RATE_MAX", "-0.1"),
    ],
)
def test_nonsense_thresholds_are_refused(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)

"""W34: the `unverified_rate` signal and its hold rule.

A document the fetch layer kept as `unverified` (its source's declared size and hash both
disagree: a stale declaration) is fetched, not failed. A run whose unverified share of
fetched documents is above the limit is `held` for the owner's review, never
quarantined; `lawc release` publishes it. Backfills and daily runs have a limit each
(`LAWC_HEALTH_UNVERIFIED_RATE_MAX_BACKFILL`, `LAWC_HEALTH_UNVERIFIED_RATE_MAX`).
"""

from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from lawc.config import Settings
from lawc.db.models import RunKind, RunVerdict
from lawc.health import Baseline, Check, assess, triage
from lawc.health.checks import UnverifiedLimits
from lawc.health.signals import measure
from lawc.health.thresholds import HealthThresholds
from lawc.health.triage import Action

if TYPE_CHECKING:
    from tests.health.conftest import MakeReview, MakeStats

BASELINE = Baseline(volumes=(100, 98, 102, 100), weekday=0)
ROOT = Path(__file__).resolve().parents[2]


def _stats(make_stats: "MakeStats", unverified: int, **kwargs: Any) -> dict[str, Any]:
    stats = make_stats(**kwargs)
    stats["unverified"] = unverified
    return stats


def test_unverified_documents_are_not_fetch_failures(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    review = make_review(stats=_stats(make_stats, 30))
    signals = measure(review, BASELINE, HealthThresholds())
    assert signals.unverified == 30
    assert signals.unverified_rate == pytest.approx(0.3)
    assert signals.fetch_failures == 0
    assert signals.fetch_failure_rate == 0.0
    assessment = assess(review, BASELINE)
    assert Check.FETCH_FAILURES not in {finding.check for finding in assessment.findings}


def test_a_run_without_the_count_has_no_unverified_documents(make_review: "MakeReview") -> None:
    signals = measure(make_review(), BASELINE, HealthThresholds())
    assert (signals.unverified, signals.unverified_rate) == (0, 0.0)
    assert measure(make_review(volume=0), BASELINE, HealthThresholds()).unverified_rate == 0.0


@pytest.mark.parametrize(
    ("unverified", "verdict"), [(0, RunVerdict.PUBLISHABLE), (5, RunVerdict.PUBLISHABLE)]
)
def test_at_or_under_the_limit_the_run_publishes(
    make_review: "MakeReview", make_stats: "MakeStats", unverified: int, verdict: RunVerdict
) -> None:
    review = make_review(stats=_stats(make_stats, unverified))  # 5 of 100 is the 0.05 limit
    assert assess(review, BASELINE).verdict.verdict is verdict


def test_over_the_limit_the_run_is_held_for_release(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    review = make_review(stats=_stats(make_stats, 6))
    assessment = assess(review, BASELINE)
    verdict = assessment.verdict
    assert verdict.verdict is RunVerdict.HELD
    assert "6 of 100 fetched documents (6%, limit 5%)" in verdict.reason
    assert "lawc release" in verdict.reason
    assert [finding.check for finding in assessment.causes] == [Check.UNVERIFIED]
    decision = triage(assessment, review)
    assert decision.actions == (Action.AWAIT_RELEASE,)
    assert decision.checks == (Check.UNVERIFIED,)


def test_every_document_unverified_is_held_never_quarantined(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    review = make_review(stats=_stats(make_stats, 100))
    assert assess(review, BASELINE).verdict.verdict is RunVerdict.HELD


def test_a_quarantine_still_wins_over_the_unverified_hold(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    stats = _stats(make_stats, 50, blank={"expression.title": 100})
    assessment = assess(make_review(stats=stats), BASELINE)
    assert assessment.verdict.verdict is RunVerdict.QUARANTINED
    assert Check.UNVERIFIED in {finding.check for finding in assessment.findings}


@pytest.mark.parametrize(
    ("kind", "verdict"),
    [
        (RunKind.BACKFILL, RunVerdict.PUBLISHABLE),
        (RunKind.SCHEDULED, RunVerdict.HELD),
        (RunKind.MANUAL, RunVerdict.HELD),
    ],
)
def test_backfills_use_their_own_limit(
    make_review: "MakeReview", make_stats: "MakeStats", kind: RunKind, verdict: RunVerdict
) -> None:
    limits = UnverifiedLimits(daily=0.05, backfill=0.4)
    review = make_review(kind=kind, stats=_stats(make_stats, 30))
    assert assess(review, BASELINE, limits=limits).verdict.verdict is verdict


@pytest.mark.parametrize(
    ("kind", "verdict"),
    [(RunKind.BACKFILL, RunVerdict.HELD), (RunKind.SCHEDULED, RunVerdict.PUBLISHABLE)],
)
def test_daily_runs_use_the_daily_limit(
    make_review: "MakeReview", make_stats: "MakeStats", kind: RunKind, verdict: RunVerdict
) -> None:
    limits = UnverifiedLimits(daily=0.4, backfill=0.05)
    review = make_review(kind=kind, stats=_stats(make_stats, 30))
    assessment = assess(review, BASELINE, limits=limits)
    assert assessment.verdict.verdict is verdict
    if verdict is RunVerdict.HELD:
        assert "backfill limit" in assessment.verdict.reason


def test_the_limits_default_to_the_settings(
    make_review: "MakeReview", make_stats: "MakeStats", monkeypatch: pytest.MonkeyPatch
) -> None:
    assert UnverifiedLimits() == UnverifiedLimits(daily=0.05, backfill=0.05)
    assert UnverifiedLimits.from_settings(Settings(_env_file=None)) == UnverifiedLimits()
    monkeypatch.setenv("LAWC_HEALTH_UNVERIFIED_RATE_MAX_BACKFILL", "0.4")
    monkeypatch.setenv("LAWC_HEALTH_UNVERIFIED_RATE_MAX", "0.1")
    assert UnverifiedLimits.from_settings() == UnverifiedLimits(daily=0.1, backfill=0.4)
    backfill = make_review(kind=RunKind.BACKFILL, stats=_stats(make_stats, 30))
    assert assess(backfill, BASELINE).verdict.verdict is RunVerdict.PUBLISHABLE  # 30% <= 40%
    daily = make_review(stats=_stats(make_stats, 11))
    assert assess(daily, BASELINE).verdict.verdict is RunVerdict.HELD  # 11% > 10%


def test_both_settings_are_in_env_example_with_their_defaults() -> None:
    lines = (ROOT / ".env.example").read_text(encoding="utf-8").splitlines()
    assert "LAWC_HEALTH_UNVERIFIED_RATE_MAX=0.05" in lines
    assert "LAWC_HEALTH_UNVERIFIED_RATE_MAX_BACKFILL=0.05" in lines
    settings = Settings(_env_file=None)
    assert settings.health_unverified_rate_max == 0.05
    assert settings.health_unverified_rate_max_backfill == 0.05


@pytest.mark.parametrize(
    "name", ["LAWC_HEALTH_UNVERIFIED_RATE_MAX", "LAWC_HEALTH_UNVERIFIED_RATE_MAX_BACKFILL"]
)
@pytest.mark.parametrize("value", ["-0.1", "1.5"])
def test_nonsense_limits_are_refused(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match="unverified"):
        Settings(_env_file=None)

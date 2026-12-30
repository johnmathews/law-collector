"""W10's acceptance criteria: the verdict for four synthetic runs, and a busy day.

- healthy: `publishable`
- volume halved: `publishable`, for a quiet day looks the same (W77); what tells them apart is
  in `test_health_short_runs.py`
- all required field values blank: `quarantined`
- WAF responses: `blocked`
- a legitimate busy day of four times the median volume, field rates intact: `publishable`

Each is asserted twice: on the pure assessment with a baseline built by hand, and through
`publish_run` against Postgres, where the evaluator reads the baseline from earlier runs.
"""

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from prometheus_client import CollectorRegistry
from sqlalchemy import select

from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Run, RunStatus, RunVerdict
from lawc.health import Baseline, HealthEvaluator, HealthMetrics, assess
from lawc.pipeline import publish_run
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.health.conftest import AddRun, MakeReview, MakeStats

# Four earlier Mondays, about 100 documents each.
HISTORY = (100, 98, 102, 100)
BASELINE = Baseline(volumes=HISTORY, weekday=0)
TOY_FIELDS = ("expression.title", "provisions", "provisions.text")
ALL_BLANK = {"expression.title": 100, "provisions": 100, "provisions.text": 500}
WAF = {"ok": 3, "blocked": 4}


def test_a_healthy_run_is_publishable(make_review: "MakeReview") -> None:
    assessment = assess(make_review(volume=100), BASELINE)
    assert assessment.verdict.verdict is RunVerdict.PUBLISHABLE
    assert "median 100" in assessment.verdict.reason


def test_a_run_with_half_the_volume_is_publishable(make_review: "MakeReview") -> None:
    assessment = assess(make_review(volume=50), BASELINE)
    assert assessment.verdict.verdict is RunVerdict.PUBLISHABLE
    assert "50 documents" in assessment.verdict.reason
    assert "median 100" in assessment.verdict.reason


def test_a_run_with_every_required_value_blank_is_quarantined(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    stats = make_stats(documents=100, blank=ALL_BLANK)
    assessment = assess(make_review(volume=100, stats=stats), BASELINE)
    assert assessment.verdict.verdict is RunVerdict.QUARANTINED
    for path in TOY_FIELDS:
        assert f"{path} is blank" in assessment.verdict.reason


def test_a_run_that_met_a_waf_is_blocked(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    # The WAF answered the feed, so discovery broke off: blocked still wins over failed.
    review = make_review(
        volume=3,
        status=RunStatus.FAILED,
        error="FetchFailedError: HTTP 202: AWS WAF challenge",
        stats=make_stats(documents=3, outcomes=WAF),
    )
    assessment = assess(review, BASELINE)
    assert assessment.verdict.verdict is RunVerdict.BLOCKED
    assert "4 requests" in assessment.verdict.reason


def test_a_busy_day_of_four_times_the_median_is_publishable(make_review: "MakeReview") -> None:
    assessment = assess(make_review(volume=400), BASELINE)
    assert assessment.verdict.verdict is RunVerdict.PUBLISHABLE
    assert "busy day" in assessment.verdict.reason


# --- the same, through publish_run and a baseline read from Postgres ------------------- #


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("healthy", RunVerdict.PUBLISHABLE),
        ("halved", RunVerdict.PUBLISHABLE),
        ("all-blank", RunVerdict.QUARANTINED),
        ("waf", RunVerdict.BLOCKED),
        ("busy-day", RunVerdict.PUBLISHABLE),
    ],
)
async def test_the_acceptance_runs_through_publish_run(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    add_run: "AddRun",
    make_stats: "MakeStats",
    monday: datetime,
    case: str,
    expected: RunVerdict,
) -> None:
    runs: dict[str, dict[str, Any]] = {
        "healthy": {"volume": 100},
        "halved": {"volume": 50},
        "all-blank": {"volume": 100, "stats": make_stats(documents=100, blank=ALL_BLANK)},
        "waf": {
            "volume": 3,
            "status": RunStatus.FAILED,
            "stats": make_stats(documents=3, outcomes=WAF),
        },
        "busy-day": {"volume": 400},
    }
    for weeks, volume in enumerate(HISTORY, start=1):
        await add_run(started_at=monday - timedelta(weeks=weeks), volume=volume)
    run_id = await add_run(started_at=monday, verdict=None, **runs[case])

    evaluator = HealthEvaluator(metrics=HealthMetrics(CollectorRegistry()))
    outcome = await publish_run(
        run_env.session_factory, run_id, config=toy.config, provider=evaluator
    )

    async with run_env.session_factory() as session:
        stored = await session.scalar(select(Run).where(Run.id == run_id))
    assert stored is not None
    assert outcome.verdict is expected, outcome.reason
    assert stored.verdict is expected
    assert stored.verdict_reason == outcome.reason

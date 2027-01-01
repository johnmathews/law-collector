"""Screening (issue #82): rules 1 to 3, judged from the run's own statistics alone.

A run those rules reject needs no change summary, so the pipeline asks `screen` before it
applies anything (docs/health.md §3). Screening must decide exactly what `assess` decides
for the same run, reason text and triage included, and stay silent about every other run.
"""

from typing import TYPE_CHECKING, Any

import pytest

from lawc.db.models import RunStatus, RunVerdict
from lawc.health import Baseline, Check, assess, screen, triage
from lawc.pipeline.verdicts import RunReview, RunScreening

if TYPE_CHECKING:
    from tests.health.conftest import MakeReview, MakeStats

BASELINE = Baseline(volumes=(100, 98, 102, 100), weekday=0)


def _screening(review: RunReview) -> RunScreening:
    """The same run before its change set is known."""
    return RunScreening(run=review.run, config=review.config, session=review.session)


REJECTED: dict[Check, tuple[dict[str, Any], dict[str, Any]]] = {
    # check: (the review's arguments, the statistics' arguments)
    Check.BLOCKED: ({}, {"outcomes": {"ok": 100, "blocked": 1}}),
    Check.COMPLETION: ({"status": RunStatus.FAILED, "error": "KeyError: 'items'"}, {}),
    Check.SCHEMA_DRIFT: ({}, {"schema_drift": {"toy-3": 4}}),
    Check.PARSE_FAILURES: ({"fetched": 100, "parsed": 90}, {"failures": {"parse": 10}}),
    Check.NULL_RATE: ({}, {"blank": {"expression.title": 100}}),
    Check.FETCH_FAILURES: (
        {"fetched": 70, "parsed": 70, "failed": 30},
        {"documents": 70, "outcomes": {"ok": 71, "error": 30}, "failures": {"fetch": 30}},
    ),
    Check.VOLUME: ({"volume": 40, "volume_min": 60}, {"documents": 40}),
}


@pytest.mark.parametrize("changed", [0, 900], ids=["few-changes", "over-the-hold-limit"])
@pytest.mark.parametrize("check", REJECTED, ids=lambda check: check.value)
def test_screening_decides_what_assess_decides(
    make_review: "MakeReview", make_stats: "MakeStats", check: Check, changed: int
) -> None:
    arguments, stats = REJECTED[check]
    review = make_review(**arguments, stats=make_stats(**stats), changed=changed)
    full = assess(review, BASELINE)
    early = screen(_screening(review), BASELINE)
    assert early is not None
    assert [finding.check for finding in early.causes] == [check]
    assert early.verdict == full.verdict  # the reason text included
    assert early.causes == full.causes
    assert early.signals == full.signals
    assert triage(early, _screening(review)) == triage(full, review)


def test_screening_keeps_the_order_and_names_every_failed_check(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    drifted = make_stats(documents=40, schema_drift={"toy-3": 40}, blank={"provisions": 40})
    review = make_review(volume=40, volume_min=60, stats=drifted)
    early = screen(_screening(review), BASELINE)
    assert early is not None
    assert early.verdict == assess(review, BASELINE).verdict
    assert [finding.check for finding in early.causes] == [
        Check.SCHEMA_DRIFT,
        Check.NULL_RATE,
        Check.VOLUME,
    ]
    refused = {**drifted, "fetch_outcomes": {"ok": 40, "blocked": 1}}
    early = screen(_screening(make_review(volume=40, stats=refused)), BASELINE)
    assert early is not None
    assert early.verdict.verdict is RunVerdict.BLOCKED


@pytest.mark.parametrize(
    ("changed", "unverified", "verdict"),
    [(0, 0, "publishable"), (900, 0, "held"), (0, 50, "held"), (900, 50, "held")],
)
def test_screening_leaves_every_other_run_to_assess(
    make_review: "MakeReview",
    make_stats: "MakeStats",
    changed: int,
    unverified: int,
    verdict: str,
) -> None:
    # A held run's change summary is what the owner reviews, so it must be worked out.
    review = make_review(stats={**make_stats(), "unverified": unverified}, changed=changed)
    assert assess(review, BASELINE).verdict.verdict == verdict
    assert screen(_screening(review), BASELINE) is None

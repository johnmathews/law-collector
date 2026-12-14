"""Triage: what should happen after a verdict. A pure function of the assessment."""

from typing import TYPE_CHECKING

from lawc.db.models import RunStatus, RunVerdict
from lawc.health import Action, Baseline, assess, triage
from lawc.pipeline.verdicts import RunReview

if TYPE_CHECKING:
    from tests.health.conftest import MakeReview, MakeStats

BASELINE = Baseline(volumes=(100, 98, 102, 100), weekday=0)
DRIFT = (Action.QUARANTINE, Action.TRY_FALLBACK_ROUTE, Action.OPEN_INCIDENT)
TRANSIENT = (Action.QUARANTINE, Action.RETRY)


def _actions(review: RunReview) -> tuple[Action, ...]:
    return triage(assess(review, BASELINE), review).actions


def test_a_publishable_run_needs_nothing(make_review: "MakeReview") -> None:
    review = make_review()
    decision = triage(assess(review, BASELINE), review)
    assert decision.actions == ()
    assert (decision.run_id, decision.source_key, decision.verdict) == (
        42,
        "toy_source",
        RunVerdict.PUBLISHABLE,
    )
    assert decision.route == "changes"


def test_a_held_run_waits_for_the_owner(make_review: "MakeReview") -> None:
    assert _actions(make_review(changed=600)) == (Action.AWAIT_RELEASE,)


def test_a_blocked_run_backs_off_and_alerts(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    stats = make_stats(outcomes={"ok": 50, "blocked": 51})
    review = make_review(status=RunStatus.FAILED, stats=stats)
    assert _actions(review) == (Action.BACK_OFF_AND_ALERT,)


def test_drift_quarantines_tries_the_fallback_and_opens_an_incident(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    blank = make_stats(blank={"provisions.text": 500})
    assert _actions(make_review(stats=blank)) == DRIFT
    assert _actions(make_review(volume=50)) == DRIFT
    assert _actions(make_review(stats=make_stats(schema_drift={"toy-3": 1}))) == DRIFT
    crashed = make_review(status=RunStatus.FAILED, error="KeyError: 'items'")
    assert _actions(crashed) == DRIFT


def test_transient_errors_are_retried(make_review: "MakeReview", make_stats: "MakeStats") -> None:
    server_errors = make_stats(outcomes={"error": 1})
    failed = make_review(volume=0, status=RunStatus.FAILED, error="HTTP 503", stats=server_errors)
    decision = triage(assess(failed, BASELINE), failed)
    assert decision.actions == TRANSIENT
    assert decision.transient
    flaky = make_stats(documents=70, outcomes={"ok": 71, "throttled": 30}, failures={"fetch": 30})
    assert _actions(make_review(volume=100, fetched=70, parsed=70, stats=flaky)) == TRANSIENT


def test_missing_documents_and_mixed_causes_are_drift(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    gone = make_stats(documents=70, outcomes={"ok": 71, "not_found": 30}, failures={"fetch": 30})
    assert _actions(make_review(volume=100, fetched=70, parsed=70, stats=gone)) == DRIFT
    mixed = make_stats(
        documents=70,
        outcomes={"ok": 71, "error": 30},
        failures={"fetch": 30},
        blank={"expression.title": 70},
    )
    assert _actions(make_review(volume=100, fetched=70, parsed=70, stats=mixed)) == DRIFT
    moved = make_stats(
        documents=70,
        outcomes={"ok": 71, "error": 30},
        failures={"fetch": 29, "host_not_allowed": 1},
    )
    assert _actions(make_review(volume=100, fetched=70, parsed=70, stats=moved)) == DRIFT

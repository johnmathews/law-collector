"""Triage: what should happen after a verdict. A pure function of the assessment."""

from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest

from lawc.db.models import RunKind, RunStatus, RunVerdict
from lawc.health import Action, Baseline, TriageDecision, assess, triage
from lawc.health.known_again import KnownAgain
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
    assert _actions(make_review(volume=50, volume_min=60)) == DRIFT
    assert _actions(make_review(stats=make_stats(schema_drift={"toy-3": 1}))) == DRIFT
    crashed = make_review(status=RunStatus.FAILED, error="KeyError: 'items'")
    assert _actions(crashed) == DRIFT


SHORT_BASELINE = Baseline(
    volumes=(100, 98, 102, 100),
    weekday=0,
    known=KnownAgain(30, tuple(f"W{number}" for number in range(10)), short_for=1),
)


@pytest.mark.parametrize(
    ("arguments", "outcomes", "actions"),
    [
        ({}, {"ok": 101}, (Action.RETRY,)),
        ({}, {"ok": 101, "error": 2, "not_found": 1}, (Action.RETRY,)),
        ({}, {"ok": 101, "throttled": 1}, ()),  # it was asked to slow down: not again today
        ({"kind": RunKind.MANUAL}, {"ok": 101}, ()),  # a person looks at it
        ({"volume": 0}, {"ok": 1}, (Action.RETRY,)),  # nothing, where 30 were due
        ({"changed": 900}, {"ok": 101}, (Action.AWAIT_RELEASE,)),
    ],
    ids=["daily", "errors", "throttled", "by-hand", "empty", "held"],
)
def test_a_daily_run_that_misses_known_documents_is_made_again(
    make_review: "MakeReview",
    make_stats: "MakeStats",
    arguments: dict[str, Any],
    outcomes: dict[str, int],
    actions: tuple[Action, ...],
) -> None:
    review = make_review(**arguments, stats=make_stats(outcomes=outcomes))
    decision = triage(assess(review, SHORT_BASELINE), review)
    assert decision.short
    assert decision.actions == actions


def test_a_run_that_moves_the_start_after_a_week_is_still_short(make_review: "MakeReview") -> None:
    """No retry: the next run moves on. But it proves nothing about an open incident."""
    known = replace(SHORT_BASELINE.known, short_for=7)
    review = make_review()
    decision = triage(assess(review, replace(SHORT_BASELINE, known=known)), review)
    assert (decision.short, decision.actions) == (True, ())
    assert not triage(assess(review, BASELINE), review).short


def test_a_whole_run_that_only_names_what_unpublished_runs_listed_is_not_short(
    make_review: "MakeReview",
) -> None:
    """The list of a wrong run would keep its own incident open."""
    review = make_review()
    assessment = assess(review, replace(BASELINE, known=KnownAgain(unpublished=("X",))))
    assert assessment.verdict.marks == {"unpublished": {"count": 1, "missing": ["X"]}}
    assert not triage(assessment, review).short


@pytest.mark.parametrize(
    ("weekday", "actions"),
    [(4, (Action.RETRY,)), (5, ()), (6, ())],
    ids=["friday", "saturday", "sunday"],
)
def test_an_empty_answer_is_asked_for_again_on_a_weekday(
    make_review: "MakeReview", weekday: int, actions: tuple[Action, ...]
) -> None:
    """Also when little was due; an empty weekend is ordinary."""
    review = make_review(volume=0)
    decision = triage(assess(review, replace(BASELINE, weekday=weekday)), review)
    assert (decision.short, decision.actions) == (True, actions)


@pytest.mark.parametrize("volume", [0, 100])
def test_a_run_that_was_made_once_more_is_not_made_again(
    make_review: "MakeReview", make_stats: "MakeStats", volume: int
) -> None:
    """Whatever the clock says: a retry that waited past midnight is still one."""
    review = make_review(volume=volume, stats=make_stats() | {"again_after": 41})
    decision = triage(assess(review, SHORT_BASELINE), review)
    assert (decision.short, decision.actions) == (True, ())


def test_transient_errors_are_retried(make_review: "MakeReview", make_stats: "MakeStats") -> None:
    server_errors = make_stats(outcomes={"error": 1})
    failed = make_review(volume=0, status=RunStatus.FAILED, error="HTTP 503", stats=server_errors)
    decision = triage(assess(failed, BASELINE), failed)
    assert decision.actions == TRANSIENT
    assert decision.transient
    flaky = make_stats(documents=70, outcomes={"ok": 71, "throttled": 30}, failures={"fetch": 30})
    assert _actions(make_review(volume=100, fetched=70, parsed=70, stats=flaky)) == TRANSIENT


def test_a_transient_decision_names_the_host_that_failed_most(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    def failing_host(by_host: dict[str, dict[str, int]] | None) -> str | None:
        stats = make_stats(outcomes={"ok": 3, "error": 2, "throttled": 2})
        if by_host is not None:
            stats["fetch_outcomes_by_host"] = by_host
        review = make_review(volume=0, status=RunStatus.FAILED, error="HTTP 503", stats=stats)
        decision = triage(assess(review, BASELINE), review)
        assert decision.actions == TRANSIENT
        return decision.failing_host

    # Errors and throttling count; a missing document does not.
    files, search = {"ok": 3, "error": 1, "not_found": 9}, {"error": 1, "throttled": 2}
    assert failing_host({"files.example": files, "search.example": search}) == "search.example"
    # No single host to avoid: two failed alike, or the run is older than the counts.
    assert failing_host({"a.example": {"error": 2}, "b.example": {"throttled": 2}}) is None
    assert failing_host(None) is None


def test_only_a_transient_decision_names_a_failing_host(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    stats = make_stats(blank={"provisions.text": 500}, outcomes={"ok": 100, "error": 1})
    stats["fetch_outcomes_by_host"] = {"a.example": {"ok": 100, "error": 1}}
    review = make_review(stats=stats)
    decision = triage(assess(review, BASELINE), review)
    assert decision.actions == DRIFT
    assert decision.failing_host is None


@pytest.fixture
def stopped(make_review: "MakeReview", make_stats: "MakeStats") -> Any:
    """Judge a run that was stopped for `why` (W61), after what `make_stats` is given."""

    def judge(why: dict[str, str], by_host: Any = None, **kwargs: Any) -> TriageDecision:
        stats = make_stats(**kwargs) | why | {"fetch_outcomes_by_host": by_host or {}}
        review = make_review(volume=9, status=RunStatus.FAILED, error="stopped", stats=stats)
        return triage(assess(review, BASELINE), review)

    return judge


LOCK, DATABASE = {"stopped": "lock"}, {"stopped": "database"}
PAUSE = {"stopped": "pause", "stopped_host": "files.example"}
KEY = {"stopped": "key"}
SILENT = {"stopped": "no_answer", "stopped_host": "files.example", "stopped_requests": 5}


@pytest.mark.parametrize("why", [LOCK, DATABASE, PAUSE, KEY, SILENT])
def test_a_stopped_run_is_run_again_whatever_was_missing(stopped: Any, why: dict[str, str]) -> None:
    """A missing document is ordinary, and says nothing about why the run stopped."""
    assert stopped(why, outcomes={"ok": 5}).actions == TRANSIENT
    assert stopped(why, outcomes={"ok": 5, "not_found": 3}).actions == TRANSIENT
    assert stopped({}, outcomes={"ok": 5, "not_found": 3}).actions == DRIFT


@pytest.mark.parametrize("why", [LOCK, DATABASE, PAUSE])
@pytest.mark.parametrize("stage", ["hash_mismatch", "host_not_allowed"])
def test_a_stopped_run_with_a_failed_hash_or_host_check_is_drift(
    stopped: Any, why: dict[str, str], stage: str
) -> None:
    assert stopped(why, outcomes={"ok": 5}, failures={stage: 1}).actions == DRIFT


def test_a_stopped_run_blames_only_the_host_that_asked_for_a_pause(stopped: Any) -> None:
    """The second such run goes round the host that is named: it must not be a healthy one."""
    by_host = {"files.example": {"ok": 5}, "search.example": {"ok": 1, "error": 2}}
    outcomes = {"ok": 6, "error": 2}
    assert stopped({}, by_host, outcomes=outcomes).failing_host == "search.example"
    assert stopped(LOCK, by_host, outcomes=outcomes).failing_host is None
    assert stopped(DATABASE, by_host, outcomes=outcomes).failing_host is None
    assert stopped(PAUSE, by_host, outcomes=outcomes).failing_host == "files.example"
    assert stopped(SILENT, by_host, outcomes=outcomes).failing_host == "files.example"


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

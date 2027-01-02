"""The checks and the order of the rules, composed with W6's completion and hold rules."""

from typing import TYPE_CHECKING

import pytest

from lawc.collectors.registry import RegisteredSource
from lawc.collectors.source_config import Health
from lawc.db.models import RunKind, RunStatus, RunVerdict
from lawc.health import Baseline, Check, HealthThresholds, assess
from lawc.pipeline import completion_rule, hold_rule
from lawc.pipeline.batch import OverFirstBatch

if TYPE_CHECKING:
    from tests.health.conftest import MakeReview, MakeStats

BASELINE = Baseline(volumes=(100, 98, 102, 100), weekday=0)
ALL_BLANK = {"expression.title": 100, "provisions": 100, "provisions.text": 500}


def _checks(assessment: object) -> set[Check]:
    return {finding.check for finding in assessment.findings}  # type: ignore[attr-defined]


def test_blocked_wins_over_every_other_check(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    stats = make_stats(documents=40, blank=ALL_BLANK, outcomes={"ok": 40, "blocked": 1})
    review = make_review(
        volume=40, volume_min=60, status=RunStatus.FAILED, error="blocked", stats=stats
    )
    assessment = assess(review, BASELINE)
    assert assessment.verdict.verdict is RunVerdict.BLOCKED
    assert {Check.BLOCKED, Check.COMPLETION, Check.NULL_RATE, Check.VOLUME} <= _checks(assessment)


def test_a_run_that_did_not_succeed_gets_w6s_completion_verdict(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    review = make_review(
        volume=10,
        status=RunStatus.FAILED,
        error="KeyError: 'items'",
        stats=make_stats(documents=10, blank=ALL_BLANK),
    )
    assessment = assess(review, BASELINE)
    assert assessment.verdict == completion_rule(review)
    assert {Check.COMPLETION, Check.NULL_RATE} <= _checks(assessment)


def test_quarantine_wins_over_hold(make_review: "MakeReview", make_stats: "MakeStats") -> None:
    # A parser that blanks every article also "changes" every work: never hold it.
    review = make_review(stats=make_stats(blank=ALL_BLANK), changed=600, published_works=1000)
    assert hold_rule(review) is not None
    assessment = assess(review, BASELINE)
    assert assessment.verdict.verdict is RunVerdict.QUARANTINED
    assert Check.HOLD in _checks(assessment)


OVER = OverFirstBatch("toy_source", run_id=42, works=201, limit=200, batch_run=7)


def test_a_run_over_the_first_batch_is_held_and_says_what_to_do(make_review: "MakeReview") -> None:
    assessment = assess(make_review(over_batch=OVER), BASELINE)
    assert assessment.verdict.verdict is RunVerdict.HELD
    assert assessment.verdict.reason == OVER.reason
    assert [cause.check for cause in assessment.causes] == [Check.FIRST_BATCH]


def test_quarantine_wins_over_the_first_batch(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    """A held run can be released later. One that a broken reader made may never be."""
    for bad in (
        {"stats": make_stats(blank=ALL_BLANK)},
        {"status": RunStatus.FAILED, "error": "broke off"},
        {"stats": make_stats(outcomes={"ok": 100, "blocked": 1})},
    ):
        verdict = assess(make_review(over_batch=OVER, **bad), BASELINE).verdict
        assert verdict.verdict in (RunVerdict.QUARANTINED, RunVerdict.BLOCKED)
        assert "first batch" not in verdict.reason


def test_the_first_batch_hides_no_other_reason_to_look(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    """Once the batch is released, `lawc release` publishes the run. So whoever does that has to
    have read all that is wrong with it."""
    stats = make_stats() | {"unverified": 40}
    plain = make_review(stats=stats, changed=600, published_works=1000)
    both = make_review(stats=stats, changed=600, published_works=1000, over_batch=OVER)
    unverified = assess(plain, BASELINE).verdict.reason
    share = hold_rule(plain)
    assert share is not None
    assessment = assess(both, BASELINE)
    assert assessment.verdict.reason.startswith(OVER.reason)
    assert unverified in assessment.verdict.reason and share.reason in assessment.verdict.reason
    assert [cause.check for cause in assessment.causes] == [Check.FIRST_BATCH]
    assert set(_checks(assessment)) == {Check.FIRST_BATCH, Check.UNVERIFIED, Check.HOLD}


@pytest.mark.parametrize("changed", [0, 499, 500, 501, 1000])
def test_held_exactly_when_w6s_hold_rule_says(make_review: "MakeReview", changed: int) -> None:
    review = make_review(changed=changed, published_works=1000)  # the toy's threshold: 50%
    held = hold_rule(review)
    verdict = assess(review, BASELINE).verdict
    assert (verdict.verdict is RunVerdict.HELD) == (held is not None)
    if held is not None:
        assert verdict == held


def test_every_failed_check_is_named_in_the_reason(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    stats = make_stats(
        documents=40,
        blank={"expression.title": 40},
        failures={"parse": 10},
        schema_drift={"toy-3": 40},
    )
    review = make_review(volume=50, volume_min=60, fetched=50, parsed=40, failed=10, stats=stats)
    assessment = assess(review, BASELINE)
    reason = assessment.verdict.reason
    assert assessment.verdict.verdict is RunVerdict.QUARANTINED
    assert reason.startswith("health checks failed: ")
    assert "toy-3 (40)" in reason
    assert "10 of 50 fetched documents failed to parse (20%, limit 5%)" in reason
    assert "expression.title is blank in 40 of 40 values (100%, limit 20%)" in reason
    assert "volume 50" in reason
    assert reason.endswith("nothing is published and the raw data stays staged")
    assert {Check.SCHEMA_DRIFT, Check.PARSE_FAILURES, Check.NULL_RATE, Check.VOLUME} == _checks(
        assessment
    )


@pytest.mark.parametrize(
    ("failures", "verdict"),
    [({"parse": 5}, RunVerdict.PUBLISHABLE), ({"parse": 6}, RunVerdict.QUARANTINED)],
)
def test_the_parse_failure_limit_is_inclusive(
    make_review: "MakeReview",
    make_stats: "MakeStats",
    failures: dict[str, int],
    verdict: RunVerdict,
) -> None:
    parsed = 100 - sum(failures.values())
    stats = make_stats(documents=parsed, failures=failures)
    review = make_review(volume=100, fetched=100, parsed=parsed, stats=stats)
    assert assess(review, BASELINE).verdict.verdict is verdict


@pytest.mark.parametrize(
    ("documents", "failed", "works", "verdict"),
    [
        (20, 4, 1, RunVerdict.PUBLISHABLE),  # one act in four languages on a quiet day
        (20, 4, 2, RunVerdict.PUBLISHABLE),
        (20, 4, 3, RunVerdict.QUARANTINED),  # three laws: the format may have changed
        (8, 4, 1, RunVerdict.PUBLISHABLE),  # exactly half
        (6, 4, 1, RunVerdict.QUARANTINED),  # more than half: nothing says that the rest is right
        (4, 4, 1, RunVerdict.QUARANTINED),
        (100, 5, 5, RunVerdict.PUBLISHABLE),  # five laws, and not over the 5%
        (20, 4, None, RunVerdict.QUARANTINED),  # a run stored before the works were counted
    ],
)
def test_a_few_unreadable_laws_do_not_stop_a_quiet_day(
    make_review: "MakeReview",
    make_stats: "MakeStats",
    documents: int,
    failed: int,
    works: int | None,
    verdict: RunVerdict,
) -> None:
    parsed = documents - failed
    stats = make_stats(documents=parsed, failures={"parse": failed})
    if works is not None:
        stats["unreadable_works"] = works
    review = make_review(
        volume=documents, fetched=documents, parsed=parsed, failed=failed, stats=stats
    )
    assert assess(review, Baseline()).verdict.verdict is verdict


def test_the_reason_of_a_published_run_names_the_documents_that_it_leaves_out(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    stats = make_stats(documents=17, failures={"parse": 1, "fetch": 2}) | {"unreadable_works": 1}
    review = make_review(volume=20, fetched=18, parsed=17, failed=3, stats=stats)
    verdict = assess(review, Baseline()).verdict
    assert verdict.verdict is RunVerdict.PUBLISHABLE
    assert "left out: 2 could not be fetched and 1 could not be read" in verdict.reason
    assert "left out" not in assess(make_review(), Baseline()).verdict.reason


def test_a_backfill_stops_at_the_limit_however_few_laws_are_unreadable(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    """A person starts it and looks at the result; it has no quiet days."""
    stats = make_stats(documents=16, failures={"parse": 4}) | {"unreadable_works": 1}
    review = make_review(
        volume=20, fetched=20, parsed=16, failed=4, stats=stats, kind=RunKind.BACKFILL
    )
    assert assess(review, Baseline()).verdict.verdict is RunVerdict.QUARANTINED


@pytest.mark.parametrize(("blank", "verdict"), [(20, "publishable"), (21, "quarantined")])
def test_the_null_rate_limit_is_inclusive(
    make_review: "MakeReview", make_stats: "MakeStats", blank: int, verdict: str
) -> None:
    review = make_review(stats=make_stats(blank={"expression.title": blank}))
    assert assess(review, BASELINE).verdict.verdict == verdict


def test_fetch_failures_above_the_limit_quarantine(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    stats = make_stats(documents=70, outcomes={"ok": 71, "error": 30}, failures={"fetch": 30})
    review = make_review(volume=100, fetched=70, parsed=70, failed=30, stats=stats)
    assessment = assess(review, BASELINE)
    assert assessment.verdict.verdict is RunVerdict.QUARANTINED
    assert "30 of 100 documents could not be fetched (30%, limit 20%)" in assessment.verdict.reason
    (finding,) = assessment.findings
    assert finding.transient


def test_the_floor_of_a_source_always_applies_and_its_ceiling_only_names_a_busy_day(
    make_review: "MakeReview", toy: RegisteredSource
) -> None:
    health = Health(volume_min=50, volume_max=200, required_fields=("expression.title",))
    config = toy.config.model_copy(update={"health": health})
    thin = Baseline(volumes=(100, 100), weekday=0)
    low = assess(make_review(volume=40, config=config), thin)
    assert low.verdict.verdict is RunVerdict.QUARANTINED
    assert "below toy_source's volume_min of 50" in low.verdict.reason
    enough = Baseline(volumes=(40, 41, 39), weekday=0)
    assert assess(make_review(volume=40, config=config), enough).verdict == low.verdict
    high = assess(make_review(volume=500, config=config), thin)
    assert high.verdict.verdict is RunVerdict.PUBLISHABLE
    assert "above toy_source's volume_max of 200" in high.verdict.reason
    assert "2 of the 3" in high.verdict.reason


def test_a_backfill_is_not_judged_on_its_volume(make_review: "MakeReview") -> None:
    assessment = assess(make_review(volume=1, kind=RunKind.BACKFILL), BASELINE)
    assert assessment.verdict.verdict is RunVerdict.PUBLISHABLE
    assert "backfill" in assessment.verdict.reason


def test_a_small_dip_is_publishable_and_says_what_was_compared(make_review: "MakeReview") -> None:
    assessment = assess(make_review(volume=95, changed=3), BASELINE)
    assert assessment.verdict.verdict is RunVerdict.PUBLISHABLE
    reason = assessment.verdict.reason
    assert "95 documents against the median 100 of 4 Monday runs" in reason
    assert "3 of 1000 published works changed or withdrawn" in reason
    assert "change threshold of 50%" in reason
    assert assessment.findings == ()


def test_thresholds_can_be_tuned(make_review: "MakeReview", make_stats: "MakeStats") -> None:
    review = make_review(volume=100, stats=make_stats(blank={"expression.title": 40}))
    assert assess(review, BASELINE).verdict.verdict == "quarantined"
    lenient = HealthThresholds(null_rate_max=0.5)
    assert assess(review, BASELINE, lenient).verdict.verdict == "publishable"

"""`cause`: one fixed word for why a run was not published, never a piece of the text (W66)."""

from collections.abc import Callable
from typing import Any

import pytest

from lawc.db.models import RunStatus, RunVerdict
from lawc.health import Baseline, Check, assess
from lawc.health.causes import CAUSES, cause
from lawc.pipeline.verdicts import CORRECTS, RunReview

MakeReview = Callable[..., RunReview]
MakeStats = Callable[..., dict[str, Any]]

MANY = Baseline(volumes=(100, 101, 99, 100), weekday=0, last_good_at=None)


def _cases(stats: MakeStats) -> dict[Check, dict[str, Any]]:
    return {
        Check.BLOCKED: {"stats": stats(outcomes={"ok": 100, "blocked": 1})},
        Check.COMPLETION: {"status": RunStatus.FAILED, "error": "is blank in 3 of 4 values"},
        Check.SCHEMA_DRIFT: {"stats": stats(schema_drift={"volume 3 is below ": 1})},
        Check.PARSE_FAILURES: {
            "parsed": 50,
            "fetched": 100,
            "failed": 50,
            "stats": stats(documents=50, failures={"parse": 50}),
        },
        Check.NULL_RATE: {"stats": stats(blank={"expression.title": 90})},
        Check.FETCH_FAILURES: {
            "parsed": 50,
            "fetched": 50,
            "failed": 50,
            "stats": stats(documents=50, outcomes={"ok": 51, "error": 50}, failures={"fetch": 50}),
        },
        Check.VOLUME: {"volume": 1},
        Check.UNVERIFIED: {"stats": stats() | {"unverified": 40}},
        Check.HOLD: {"changed": 900},
    }


@pytest.mark.parametrize("check", list(Check))
def test_the_word_is_the_check_that_decided(
    check: Check, make_review: MakeReview, make_stats: MakeStats
) -> None:
    """The texts come from the checks themselves, so a check that is worded anew fails here."""
    assessment = assess(make_review(**_cases(make_stats)[check]), MANY)
    assert assessment.causes[0].check is check, assessment.verdict.reason
    word = cause(assessment.verdict.verdict, assessment.verdict.reason, corrects=False)
    assert word == ("too_many_changes" if check is Check.HOLD else check.value)


@pytest.mark.parametrize("corrects", [True, False])
def test_a_held_correction_has_a_word_of_its_own(corrects: bool, make_review: MakeReview) -> None:
    reason = "3 of 9 published works changed or withdrawn (33%); and more"
    word = cause(RunVerdict.HELD, reason, corrects=corrects)
    assert word == ("correction" if corrects else "too_many_changes")
    assert CORRECTS == "corrects"


def test_a_published_run_has_no_cause() -> None:
    assert cause(RunVerdict.PUBLISHABLE, "released by a person", corrects=True) == "none"


@pytest.mark.parametrize("verdict", [RunVerdict.HELD, RunVerdict.QUARANTINED])
@pytest.mark.parametrize("reason", [None, "", "a text about a person: volume, fetch_failures"])
def test_an_unknown_text_is_other(verdict: RunVerdict, reason: str | None) -> None:
    assert cause(verdict, reason, corrects=False) == "other"


def test_the_words_are_a_fixed_list() -> None:
    assert {check.value for check in Check} - {"hold"} <= set(CAUSES)

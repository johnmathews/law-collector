"""`cause`: one fixed word for why a run was not published, never a piece of the text (W66)."""

import inspect
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from lawc.db.models import RunStatus, RunVerdict
from lawc.health import Baseline, Check, assess
from lawc.health.causes import CAUSES, cause, failed_checks
from lawc.pipeline import publish, service
from lawc.pipeline.batch import OverFirstBatch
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
        Check.VOLUME: {"volume": 1, "volume_min": 60},
        Check.UNVERIFIED: {"stats": stats() | {"unverified": 40}},
        Check.FIRST_BATCH: {"over_batch": OverFirstBatch("toy_source", 42, 201, 200, None)},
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


async def test_a_run_that_failed_in_our_own_code_has_a_word_too() -> None:
    """These texts come from the pipeline, which rejects a run it cannot judge or publish."""

    async def ask() -> None:
        msg = "volume 3 is below 9"
        raise RuntimeError(msg)

    verdict, _ = await publish._fail_closed(ask, 1)
    assert verdict is not None
    assert cause(verdict.verdict, verdict.reason, corrects=False) == "provider_error"
    failure = await publish._apply_all(SimpleNamespace(session=None), 1)  # type: ignore[arg-type]
    assert cause(RunVerdict.QUARANTINED, failure, corrects=False) == "apply"
    assert 'f"its publish died {attempts + 1} times (' in inspect.getsource(service)
    died = "its publish died 3 times (the process was killed, out of memory perhaps"
    assert cause(RunVerdict.QUARANTINED, died, corrects=False) == "publish_died"


def test_every_failed_check_of_a_reason_is_named(
    make_review: MakeReview, make_stats: MakeStats
) -> None:
    """`cause` gives the first; a repair session is told all of them."""
    stats = make_stats(blank={"expression.title": 90}, schema_drift={"v9": 1})
    assessment = assess(make_review(stats=stats), MANY)
    assert failed_checks(assessment.verdict.reason) == tuple(
        c.check.value for c in assessment.causes
    )
    assert len(assessment.causes) == 2
    assert failed_checks(None) == failed_checks("worded anew") == ()


def test_a_published_run_has_no_cause() -> None:
    assert cause(RunVerdict.PUBLISHABLE, "released by a person", corrects=True) == "none"


@pytest.mark.parametrize("verdict", [RunVerdict.HELD, RunVerdict.QUARANTINED])
@pytest.mark.parametrize("reason", [None, "", "a text about a person: volume, fetch_failures"])
def test_an_unknown_text_is_other(verdict: RunVerdict, reason: str | None) -> None:
    assert cause(verdict, reason, corrects=False) == "other"


def test_the_words_are_a_fixed_list() -> None:
    assert {check.value for check in Check} - {"hold"} <= set(CAUSES)

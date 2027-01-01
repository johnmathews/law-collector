"""What a verdict and an alert say about downloads that brought no document (W80)."""

from typing import TYPE_CHECKING, Any

import pytest
from prometheus_client import CollectorRegistry

from lawc.db.models import RunStatus, RunVerdict
from lawc.health import Baseline, HealthMetrics, assess, restore_verdicts, triage
from lawc.health.causes import cause, failed_checks
from lawc.health.checks import Check
from lawc.health.triage import Action
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.health.conftest import AddRun, MakeReview, MakeStats

URL = "https://portal.example/doc/"
PAGE = "HTTP 200 with a web page (title 'Subscribe now') in place of a document"
SERVER = "HTTP 500 is not a success status for this host"


def failed(*reasons: str, stage: str = "fetch") -> list[dict[str, Any]]:
    return [
        {"stage": stage, "reason": f"fetch error for {URL}{n}: {reason}"}
        for n, reason in enumerate(reasons)
    ]


def _stats(make_stats: "MakeStats", named: list[dict[str, Any]]) -> dict[str, Any]:
    stats = make_stats(documents=70, failures={"fetch": 30}, outcomes={"ok": 71, "error": 30})
    return stats | {"failed_documents": named}


def _in_place(make_stats: "MakeStats", **outcomes: int) -> dict[str, Any]:
    """30 of 100 documents ended in a web page, after or with these answers."""
    others = {"ok": 70, "not_found": 0} | outcomes
    stats = make_stats(documents=70, failures={"web_page": 30}, outcomes=others)
    aside = {name: count for name, count in outcomes.items() if name != "ok"}
    return stats | {"web_pages": 30, "outcomes_set_aside": aside}


@pytest.mark.parametrize(
    "outcomes",
    [{"error": 30}, {"error": 30, "not_found": 30}, {"ok": 30}, {"ok": 30, "not_found": 30}],
    ids=["fetched", "after a 404", "read", "read after a 404"],
)
def test_web_pages_are_passing_whoever_knows_them(
    make_review: "MakeReview", make_stats: "MakeStats", outcomes: dict[str, int]
) -> None:
    """The fetch layer knows most by themselves, a reader the others: their download went well.
    The 404 of a format that the document does not have says nothing about the page."""
    stats = _in_place(make_stats, **outcomes)
    review = make_review(parsed=70, failed=30, stats=stats)
    assessment = assess(review, Baseline())
    assert assessment.verdict.reason.startswith(
        "health checks failed: 30 of 100 documents could not be fetched"
    )
    assert triage(assessment, review).transient


@pytest.mark.parametrize("listed", ["a bug", "a web page"])
def test_a_web_page_hides_no_crash_of_the_collector(
    make_review: "MakeReview", make_stats: "MakeStats", listed: str
) -> None:
    """The list has a new layout, and one of ten documents ended in a page. Only an answer to
    the list itself makes the failed run a passing one."""
    outcomes = {"ok": 10, "error": 1} if listed == "a bug" else {"ok": 9, "error": 2}
    stats = make_stats(documents=9, failures={"web_page": 1}, outcomes=outcomes)
    stats |= {"web_pages": 1, "outcomes_set_aside": {"error": 1}}
    review = make_review(
        parsed=9,
        failed=1,
        status=RunStatus.FAILED,
        error="CollectorError: the list has a new layout",
        stats=stats,
    )
    decision = triage(assess(review, Baseline()), review)
    assert (Action.OPEN_INCIDENT in decision.actions) is (listed == "a bug")


def test_words_further_on_in_a_reason_are_not_taken_for_ours(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    title = f"no mark of an EU document (title 'fetch error for {URL}: HTTP 403 Forbidden')"
    stats = make_stats(documents=97, failures={"web_page": 1}, outcomes={"ok": 98})
    stats |= {"web_pages": 1, "failed_documents": [{"stage": "web_page", "reason": title}]}
    reason = assess(make_review(parsed=97, stats=stats), Baseline()).verdict.reason
    assert "such as: no mark of an EU document (title 'fetch error" in reason


def test_a_404_for_one_format_is_no_loss_when_the_document_came_in_another(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    outcomes = {"ok": 70, "error": 30, "not_found": 60}
    stats = make_stats(documents=70, failures={"fetch": 30}, outcomes=outcomes)
    stats["outcomes_set_aside"] = {"not_found": 60}
    review = make_review(parsed=70, failed=30, stats=stats)
    assert triage(assess(review, Baseline()), review).transient


@pytest.mark.parametrize(("refused", "passing"), [(10, True), (15, False), (30, False)])
def test_a_406_counts_as_a_file_that_does_not_exist(
    make_review: "MakeReview", make_stats: "MakeStats", refused: int, passing: bool
) -> None:
    """The fetch layer calls it an `error`, which would look passing."""
    stats = make_stats(documents=70, failures={"fetch": 30}, outcomes={"ok": 70, "error": 30})
    stats["not_acceptable"] = refused
    review = make_review(parsed=70, failed=30, stats=stats)
    assert triage(assess(review, Baseline()), review).transient is passing


def test_documents_that_are_gone_still_count_beside_web_pages(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    stats = make_stats(
        documents=30,
        failures={"web_page": 30, "fetch": 40},
        outcomes={"ok": 30, "error": 30, "not_found": 70},
    )
    stats |= {"web_pages": 30, "outcomes_set_aside": {"error": 30, "not_found": 30}}
    review = make_review(parsed=30, failed=70, stats=stats)
    assert Action.OPEN_INCIDENT in triage(assess(review, Baseline()), review).actions


def test_a_verdict_names_the_most_frequent_reason_of_the_failed_downloads(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    stats = _stats(make_stats, failed(SERVER, PAGE, PAGE) + failed("odd", "odd", "odd", stage="x"))
    review = make_review(volume=100, parsed=70, failed=30, stats=stats)
    assessment = assess(review, Baseline())
    reason = assessment.verdict.reason
    assert "with fetch outcomes error 30, ok 71, most often: " + PAGE in reason
    assert cause(RunVerdict.QUARANTINED, reason, corrects=False) == Check.FETCH_FAILURES
    # Passing: it is collected again, and no incident and no session follow.
    assert Action.OPEN_INCIDENT not in triage(assessment, review).actions


@pytest.mark.parametrize("part", ["normal", "look-back"])
def test_a_published_run_names_a_web_page_from_the_first_one_on(
    make_review: "MakeReview", make_stats: "MakeStats", part: str
) -> None:
    """One page among other failures, or in the look-back, stops no run. It is named all the
    same: a page that asks for payment comes back each day."""
    named = failed(SERVER, SERVER, PAGE)
    named[-1]["stage"] = "web_page"
    stats = make_stats(documents=97, failures={"fetch": 3}, outcomes={"ok": 97, "error": 3})
    stats["web_pages"] = 1
    stats |= {"failed_documents": named} if part == "normal" else {}
    stats |= {"look_back": {"failed_documents": named}} if part == "look-back" else {}
    verdict = assess(make_review(parsed=97, stats=stats), Baseline()).verdict
    assert verdict.verdict is RunVerdict.PUBLISHABLE
    assert f"; 1 web page in place of a document or a list, such as: {PAGE}" in verdict.reason


def test_web_pages_after_the_fifty_named_failures_are_counted_all_the_same(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    stats = make_stats(documents=97, failures={"fetch": 3}, outcomes={"ok": 97, "error": 3})
    stats |= {"web_pages": 2, "failed_documents": failed(SERVER, f"HTTP 500 {PAGE}")}
    reason = assess(make_review(parsed=97, stats=stats), Baseline()).verdict.reason
    assert reason.endswith("; 2 web pages in place of a document or a list")


def test_redirects_to_one_host_count_as_one_reason(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    to_login = "redirect to login.example, which has no fetch policy: https://login.example/?doc="
    stats = _stats(make_stats, failed(SERVER, to_login + "1", to_login + "2"))
    reason = assess(make_review(parsed=70, stats=stats), Baseline()).verdict.reason
    assert "most often: redirect to login.example, which has no fetch policy; " in reason


def test_words_of_a_portal_name_no_check_and_stay_short(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    odd = "HTTP 200: Even geduld; documents declare schema versions that x; " + "y" * 900
    stats = _stats(make_stats, failed(odd))
    reason = assess(make_review(parsed=70, stats=stats), Baseline()).verdict.reason
    assert failed_checks(reason) == (Check.FETCH_FAILURES.value,)
    assert "y" * 200 not in reason


def test_a_verdict_without_a_named_failure_reads_as_before(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    reason = assess(make_review(parsed=70, stats=_stats(make_stats, [])), Baseline()).verdict.reason
    assert "most often" not in reason


@pytest.mark.parametrize(
    "answer",
    [
        "HTTP 200 with a login page",
        "HTTP 401: the portal asks for a login",
        "HTTP 402: the portal asks for payment",
        "HTTP 403 Forbidden",
    ],
)
def test_a_blocked_run_says_what_the_portal_answered_and_how_to_go_on(
    make_review: "MakeReview", make_stats: "MakeStats", answer: str
) -> None:
    stats = make_stats(documents=3, outcomes={"ok": 3, "blocked": 1})
    stats |= {"closed_host": "portal.example", "refused": answer}
    review = make_review(
        parsed=3,
        status=RunStatus.FAILED,
        error=f"CollectorError: the feed request failed: blocked ({answer}) for {URL}",
        stats=stats,
    )
    verdict = assess(review, Baseline()).verdict
    assert verdict.verdict is RunVerdict.BLOCKED
    assert verdict.reason.startswith(f"the source refused 1 request ({answer}), so ")
    look, opens = verdict.reason.index("look at"), verdict.reason.index("`lawc rates open ")
    assert look < opens
    assert "`lawc rates open portal.example --rate N --by WHO --why WHY`" in verdict.reason
    assert "`lawc rates show portal.example`" in verdict.reason


def test_a_run_that_met_a_closed_portal_says_that_it_may_have_been_closed_before(
    make_review: "MakeReview", make_stats: "MakeStats"
) -> None:
    review = make_review(
        parsed=0,
        status=RunStatus.FAILED,
        error="HostClosedError: closed by hand (since yesterday, John)",
        stats=make_stats(documents=0, outcomes={"blocked": 1}),
    )
    reason = assess(review, Baseline()).verdict.reason
    assert "or its portal was closed already" in reason
    assert "`lawc rates open HOST --rate N --by WHO --why WHY`" in reason


async def test_the_gauge_shows_the_web_pages_of_the_latest_judged_run(
    run_env: RunEnvironment, add_run: "AddRun"
) -> None:
    registry = CollectorRegistry()
    metrics = HealthMetrics(registry)

    async def shown() -> float | None:
        await restore_verdicts(run_env.session_factory, ["toy_source"], metrics)
        return registry.get_sample_value("lawc_health_run_web_pages", {"source": "toy_source"})

    assert await shown() is None
    await add_run(stats={"web_pages": 2})  # published without them
    assert await shown() == 2
    await add_run(stats={"web_pages": 1}, verdict=None)
    assert await shown() == 2  # not judged yet
    await add_run(stats={"failed_documents": failed(PAGE)})  # words alone are no web page
    assert await shown() == 0

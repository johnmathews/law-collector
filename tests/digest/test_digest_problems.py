"""What counts as a problem, when it is resolved, and that each is in the email once."""

import json
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from lawc.db.models import RunKind, RunStatus, RunVerdict
from lawc.db.models.healer import IncidentState
from lawc.digest.commands import backfill, correct, lawc
from lawc.digest.facts import (
    SOME,
    AlertFact,
    ClosedPortal,
    Facts,
    GoingOn,
    IncidentFact,
    MissedRun,
    MissingDocument,
    SourceInfo,
)
from lawc.digest.problems import RULES, SERVER_RULES, Problem, problems

if TYPE_CHECKING:
    from tests.digest.digest_helpers import AT, HOST, HOUR, SINCE, alert, facts, run
else:  # pytest puts this folder on the path, not the repository
    from digest_helpers import AT, HOST, HOUR, SINCE, alert, facts, run

REPO = Path(__file__).resolve().parents[2]
V, K = RunVerdict, RunKind
NOT_FETCHED = "health checks failed: 18447 of 56803 documents could not be fetched (32%, limit 20%)"
UNVERIFIED = "3 of 37 fetched documents (8%, limit 5%) are unverified: the rest"
BROKEN_OFF = "the run failed before discovery finished (FetchFailedError: secret-looking text)"


def only(found: Facts) -> Problem:
    (problem,) = problems(found)
    return problem


def test_a_day_without_trouble_has_no_problems() -> None:
    cancelled = run(2, None, 3, status=RunStatus.CANCELLED)
    assert problems(facts(run(1, V.PUBLISHABLE, 4), cancelled)) == []


# --- runs ------------------------------------------------------------------------- #


def test_a_held_run_waits_for_the_owner() -> None:
    problem = only(facts(run(52, V.HELD, 4, reason=UNVERIFIED)))
    assert (problem.name, problem.what) == ("Dutch laws", "daily run held for review")
    assert problem.needs and not problem.resolved
    assert problem.command == lawc("release", "52")
    assert problem.text.startswith("3 of 37 documents did not match the size and checksum")


def test_a_later_run_does_not_resolve_a_held_one_unless_it_read_the_same_days() -> None:
    held, later = run(1, V.HELD, 30), run(2, V.PUBLISHABLE, 4)
    assert only(facts(held, later)).needs
    overtaken = run(1, V.HELD, 30, overtaken_by=2)
    problem = only(facts(overtaken, later))
    assert problem.ended == later.published
    assert problem.text == "A later run was published."


def test_a_released_run_is_resolved_when_it_was_released() -> None:
    released = run(1, V.PUBLISHABLE, 5, reason=UNVERIFIED, released=True, published=AT - HOUR)
    problem = only(facts(released))
    assert (problem.what, problem.ended) == ("daily run held for review", AT - HOUR)
    assert problem.text.endswith("You released it.")


def test_a_run_released_the_day_before_is_in_the_email_of_that_day_only() -> None:
    released = run(1, V.PUBLISHABLE, 40, released=True, published=SINCE - HOUR)
    assert problems(facts(released)) == []


@pytest.mark.parametrize("verdict", [V.QUARANTINED, None])
def test_a_rejected_run_is_resolved_by_a_later_one_of_its_kind(verdict: RunVerdict | None) -> None:
    status = RunStatus.FAILED
    bad = run(1, verdict, 4.25, status=status, reason=BROKEN_OFF, unreachable=True)
    assert only(facts(bad)).needs
    backfill = run(2, V.PUBLISHABLE, 3, kind=K.BACKFILL)
    assert only(facts(bad, backfill)).needs  # it does not do the daily run's work
    good = run(3, V.PUBLISHABLE, 3.75, kind=K.MANUAL)
    problem = only(facts(bad, good))
    assert problem.ended == good.published and not problem.needs
    assert "secret-looking" not in problem.text


def test_only_a_run_that_did_its_work_resolves_a_backfill() -> None:
    again = "daily --route events --from 2020-01-01 --to 2020-12-31"
    bad = run(1, V.QUARANTINED, 40, kind=K.BACKFILL, reason=NOT_FETCHED, again=again)
    others = (run(2, V.PUBLISHABLE, 5, kind=K.BACKFILL), run(3, V.PUBLISHABLE, 4))
    problem = only(facts(bad, *others))
    assert problem.needs and not problem.daily
    assert problem.command == backfill(1, again)
    redone = replace(bad, redone_by=(2,))
    resolved = only(facts(redone, *others))
    assert resolved.ended == AT - 5 * HOUR
    assert resolved.text.endswith("A later run did the same work.")
    # Itself rejected, and then its files were read again.
    second = run(2, V.QUARANTINED, 5, kind=K.BACKFILL)
    third = run(3, V.PUBLISHABLE, 4, kind=K.BACKFILL, rereads=2)
    assert all(p.resolved for p in problems(facts(redone, second, third)))
    assert problem.text.startswith("18,447 of 56,803 documents could not be downloaded.")


def test_a_rejected_run_is_resolved_when_its_files_are_read_again() -> None:
    first = run(1, V.QUARANTINED, 40, kind=K.BACKFILL)
    again = run(2, V.QUARANTINED, 30, kind=K.BACKFILL, rereads=1)
    last = run(3, V.PUBLISHABLE, 5, kind=K.BACKFILL, rereads=2)
    other = run(4, V.QUARANTINED, 39, kind=K.BACKFILL, source="eu")
    found = problems(facts(first, again, last, other))
    assert [(p.name, p.resolved) for p in found] == [("EU law", False), ("Dutch laws", True)]
    assert found[1].what == "one-time collection rejected (2 times)"
    assert "read again" in found[1].text


def test_reading_one_run_again_does_not_resolve_a_later_one() -> None:
    old = run(1, V.QUARANTINED, 90, kind=K.BACKFILL)
    bad = run(2, V.QUARANTINED, 20, kind=K.BACKFILL)
    again = run(3, V.PUBLISHABLE, 5, kind=K.BACKFILL, rereads=1)
    assert [p.resolved for p in problems(facts(old, bad, again))] == [False, True]


def test_a_backfill_that_was_killed_is_closed_by_the_owner() -> None:
    # It stores neither its route nor its days, so no later run can be shown to have done its work.
    killed = [run(n, None, 40 - n, kind=K.BACKFILL, status=RunStatus.FAILED) for n in (45, 46, 47)]
    good = run(51, V.PUBLISHABLE, 4, kind=K.BACKFILL)
    one = only(facts(killed[0], good))
    assert one.needs and one.command == lawc("runs", "cancel", "45")
    assert "not recorded what run 45 had to collect" in one.text
    every = only(facts(*killed, good))
    assert every.what == "one-time collection stopped halfway (3 times)"
    assert "runs 45, 46 and 47" in every.text
    assert every.command.splitlines() == [
        lawc("runs", "cancel", str(number)) for number in (45, 46, 47)
    ]
    closed = replace(killed[0], status=RunStatus.CANCELLED)
    assert problems(facts(closed, good)) == []


def test_only_a_run_without_a_verdict_is_closed_by_hand() -> None:
    # `lawc runs cancel` refuses a run that was judged.
    problem = only(facts(run(7, V.QUARANTINED, 4, kind=K.BACKFILL)))
    assert problem.needs and "what run 7 had to collect" in problem.text
    assert problem.command == backfill(7, "daily --from DATE --to DATE")


def test_the_owner_sees_which_collections_came_after_one_that_was_killed() -> None:
    killed = run(5, None, 90, kind=K.BACKFILL, status=RunStatus.FAILED)
    assert "No other one-time collection was published since." in only(facts(killed)).text
    later = [
        run(n, V.PUBLISHABLE, 80 - n, kind=K.BACKFILL, work=f"events, {n}", documents=documents)
        for n, documents in ((9, 20_000), (11, 3), (12, 50_000), (14, 4), (15, 5))
    ]
    others = [run(16, V.PUBLISHABLE, 5), run(17, V.PUBLISHABLE, 4, kind=K.BACKFILL, rereads=9)]
    assert (
        "Published since: run 12 on Sat 26 Dec (events, 12; 50,000 documents), "
        "run 9 on Sat 26 Dec (events, 9; 20,000 documents), "
        "run 15 on Sat 26 Dec (events, 15; 5 documents) and 2 smaller. "
        "If they did its work, or nobody needs it, close it:"
    ) in only(facts(killed, *later, *others)).text


@pytest.mark.parametrize("kind", [K.SCHEDULED, K.BACKFILL])
def test_a_killed_run_cannot_be_closed_while_its_source_is_busy(kind: RunKind) -> None:
    killed = [run(n, None, 40 - n, kind=K.BACKFILL, status=RunStatus.FAILED) for n in (5, 6)]
    going = (GoingOn("daily", kind, AT - HOUR),)
    for runs in (killed[:1], killed):
        problem = only(facts(*runs, going_on=going))
        assert problem.needs and problem.command == ""
        assert "Wait until it ends" in problem.text
    elsewhere = (GoingOn("eu", kind, AT - HOUR),)
    assert only(facts(killed[0], going_on=elsewhere)).command


def test_of_many_killed_runs_three_commands_are_there() -> None:
    killed = [run(n, None, 40 - n, kind=K.BACKFILL, status=RunStatus.FAILED) for n in range(1, 6)]
    problem = only(facts(*killed))
    assert len(problem.command.splitlines()) == 3 and "2 more go the same way" in problem.text


def test_works_that_are_too_many_to_name_are_asked_for() -> None:
    again = f"daily --route sparql --works {SOME}"
    problem = only(facts(run(3, V.QUARANTINED, 4, kind=K.BACKFILL, again=again)))
    assert problem.command == backfill(3, again) and "in place of ID" in problem.text


def test_backfills_with_other_work_are_not_one_line() -> None:
    both = [run(n, V.QUARANTINED, 9 - n, kind=K.BACKFILL, again=f"x {n}") for n in (1, 2)]
    assert {p.command for p in problems(facts(*both))} == {backfill(1, "x 1"), backfill(2, "x 2")}


def test_a_backfill_that_the_portal_refused_still_has_its_work_to_do() -> None:
    refused = run(1, V.BLOCKED, 30, kind=K.BACKFILL, again="x")
    closed = only(facts(refused, closed=(ClosedPortal(HOST, AT - 30 * HOUR),)))
    assert closed.command == lawc("rates", "show", HOST) and closed.daily
    good = run(2, V.PUBLISHABLE, 4)
    for known in (True, False):
        problem = only(facts(refused, good, closed_known=known))
        assert problem.what == "one-time collection refused by the portal"
        assert problem.command == backfill(1, "x") and problem.needs and not problem.daily
    assert only(facts(replace(refused, redone_by=(2,)), good)).resolved


def test_a_rejected_correction_says_how_to_make_it_again() -> None:
    correction = run(1, V.QUARANTINED, 4, kind=K.BACKFILL, corrects=True)
    assert only(facts(correction)).command == correct("daily")


def test_a_backfill_that_goes_on_says_nothing_about_a_daily_run() -> None:
    going = (GoingOn("daily", K.BACKFILL, AT - HOUR),)
    assert only(facts(run(1, V.QUARANTINED, 4), going_on=going)).needs


def test_everything_that_needs_the_owner_says_what_to_do() -> None:
    needing = {name: rule for name, rule in (RULES | SERVER_RULES).items() if rule.needs}
    fired = [
        AlertFact(name, {"source": "daily", "role": "worker"}, AT - HOUR, None) for name in needing
    ]
    found = problems(facts(alerts=tuple(fired)))
    assert len(found) == len(needing)
    for problem in found:
        assert problem.needs and problem.text.endswith(":"), problem
        assert problem.command and "{" not in problem.command + problem.what, problem


def test_a_correction_is_resolved_by_its_release_only() -> None:
    correction = run(1, V.HELD, 30, kind=K.BACKFILL, corrects=True)
    problem = only(facts(correction, run(2, V.PUBLISHABLE, 4, kind=K.BACKFILL)))
    assert problem.what == "correction of published documents held for review" and problem.needs


def test_a_refusal_needs_the_owner_while_the_portal_is_closed() -> None:
    refused = run(1, V.BLOCKED, 24.5)
    closed = only(facts(refused, closed=(ClosedPortal(HOST, AT - 25 * HOUR),)))
    assert closed.needs and closed.command == lawc("rates", "show", HOST)
    opened = only(facts(refused))
    assert not opened.needs and "open again" in opened.text
    # For a day long ago nobody knows whether it was closed: say the worse.
    assert only(facts(refused, closed_known=False)).needs


def test_any_later_run_shows_that_the_portal_answers_again() -> None:
    good = run(2, V.PUBLISHABLE, 3, kind=K.BACKFILL)
    problem = only(facts(run(1, V.BLOCKED, 24.5), good))
    assert (problem.what, problem.resolved) == ("the portal refused access", True)


def test_a_try_that_goes_on_now_is_waited_for() -> None:
    going = GoingOn("daily", K.SCHEDULED, AT - HOUR)
    problem = only(facts(run(1, V.QUARANTINED, 4), going_on=(going,)))
    assert not problem.needs and not problem.resolved


def test_a_trial_of_a_source_without_daily_runs_does_not_need_the_owner() -> None:
    trial = run(1, V.QUARANTINED, 4, source="eu", kind=K.MANUAL)
    assert not only(facts(trial)).needs


def test_a_source_that_is_switched_off_is_not_waited_for() -> None:
    off = (SourceInfo("daily", "Dutch laws", enabled=False),)
    assert problems(facts(run(1, V.QUARANTINED, 40), sources=off)) == []
    assert only(facts(run(1, V.QUARANTINED, 4), sources=off))


@pytest.mark.parametrize(
    ("reason", "corrects", "what", "text"),
    [
        (
            "health checks failed: 3 of 9 fetched documents failed to parse (33%)",
            False,
            "daily run rejected",
            "3 of 9 documents could not be read.",
        ),
        (
            "health checks failed: documents declare schema versions that x's source.toml",
            False,
            "daily run rejected",
            "The portal used a new version of its file format, which we could not read yet.",
        ),
        (
            "health checks failed: title is blank in 9 of 10 values (90%)",
            False,
            "daily run rejected",
            "A field that every document has was often empty.",
        ),
        (
            "health checks failed: volume 1 is below daily's volume_min of 5",
            False,
            "daily run rejected",
            "It found too few documents.",
        ),
        (
            "the run failed before discovery finished (ValueError: x)",
            False,
            "daily run failed",
            "It stopped on an error before its list was complete.",
        ),
        (
            "could not compute the change set: x",
            False,
            "daily run not published",
            "Publishing it failed on an error of our own.",
        ),
        ("something new", False, "daily run rejected", "Its health checks failed."),
    ],
)
def test_every_reason_has_words_of_its_own(
    reason: str, corrects: bool, what: str, text: str
) -> None:
    problem = only(facts(run(1, V.QUARANTINED, 4, reason=reason, corrects=corrects)))
    assert problem.what == what and problem.text.startswith(text)


def test_too_many_changes_are_counted() -> None:
    reason = "7371 of 46632 published works changed or withdrawn (16%)"
    problem = only(facts(run(1, V.HELD, 4, reason=reason)))
    assert problem.text.startswith("It changes 7,371 of 46,632 published documents.")
    assert only(facts(run(1, V.HELD, 4, reason="something new"))).needs


def test_a_reason_without_numbers_leaves_the_sentence_out() -> None:
    reason = "of the fetched documents, some are unverified"
    text = only(facts(run(1, V.HELD, 4, reason=reason))).text
    assert text and "documents" not in text.split(".")[0]


def test_two_held_runs_are_two_problems() -> None:
    found = problems(facts(run(1, V.HELD, 30), run(2, V.HELD, 4)))
    assert {problem.command for problem in found} == {lawc("release", n) for n in "12"}


# --- daily runs that never came, and documents ------------------------------------ #


def test_a_daily_run_that_never_came_needs_the_owner() -> None:
    missed = MissedRun("daily", AT - 4 * HOUR, None, 2)
    problem = only(facts(missed=(missed, MissedRun("gone", AT, None))))
    assert problem.what == "daily run did not start (2 times)" and problem.needs
    assert problem.command == lawc("run", "daily", "--defer")
    assert not only(facts(missed=(MissedRun("daily", AT - 30 * HOUR, AT - HOUR),))).needs


def _document(name: str, ago: float, arrived: float | None = None) -> MissingDocument:
    came = None if arrived is None else AT - arrived * HOUR
    return MissingDocument("daily", name, AT - ago * HOUR, unread=True, arrived=came)


def test_a_missing_document_stays_until_it_is_there() -> None:
    first = only(facts(missing=(_document("stcrt-1", 4),)))
    assert first.what == "1 document missing" and not first.needs
    assert first.text == "stcrt-1 could not be read. The rest is published."
    later = only(facts(missing=(_document("stcrt-1", 400),)))
    assert not later.resolved and later.text == first.text
    came = only(facts(missing=(_document("stcrt-1", 400, 2),)))
    assert came.resolved and came.text == "We have stcrt-1 now."
    assert problems(facts(missing=(_document("stcrt-1", 400, 30),))) == []


def test_a_newer_version_that_failed_has_a_line_of_its_own() -> None:
    older = replace(_document("law-1", 4), older=True)
    found = problems(facts(missing=(older, _document("law-2", 5))))
    assert [(p.what, p.text) for p in found] == [
        (
            "1 document not up to date",
            "The newest version of law-1 could not be read. We still have an older one.",
        ),
        ("1 document missing", "law-2 could not be read. The rest is published."),
    ]
    came = replace(older, arrived=AT - HOUR)
    assert only(facts(missing=(came,))).text == "We have the newest version of law-1 now."


def test_many_missing_documents_are_one_line() -> None:
    documents = tuple(_document(f"doc-{n}", 4) for n in range(1200))
    problem = only(facts(missing=documents))
    assert problem.what == "1,200 documents missing"
    assert problem.text.startswith("doc-0, doc-1, doc-2 and 1,197 more could not be read")


def test_the_id_of_a_document_cannot_be_long_or_steer_anything() -> None:
    text = only(facts(missing=(_document("a\n\x1b[31m" + "b" * 500, 4),))).text
    assert "\n" not in text and "\x1b" not in text and len(text) < 160


# --- incidents --------------------------------------------------------------------- #


def _incident(state: IncidentState, **more: Any) -> IncidentFact:
    return IncidentFact("k", "daily", state, 1, 2, AT - 5 * HOUR, **more)


@pytest.mark.parametrize(
    ("state", "needs", "says"),
    [
        (IncidentState.OPEN, False, "has not started"),
        (IncidentState.INVESTIGATING, False, "started on it"),
        (IncidentState.FIX_PROPOSED, True, "Review its pull request"),
        (IncidentState.PARTLY_HEALED, True, "Look at its pull request"),
        (IncidentState.UNHEALED, True, "could not repair it"),
    ],
)
def test_an_incident_and_its_runs_are_one_problem(
    state: IncidentState, needs: bool, says: str
) -> None:
    link = "https://github.example.test/pull/7"
    runs = (run(1, V.QUARANTINED, 5, reason=NOT_FETCHED), run(2, V.QUARANTINED, 4))
    problem = only(facts(*runs, incidents=(_incident(state, pull_request=link),)))
    assert (problem.needs, problem.runs) == (needs, frozenset({1, 2}))
    assert says in problem.text
    if state in {IncidentState.FIX_PROPOSED, IncidentState.PARTLY_HEALED}:
        assert problem.command == link


def test_with_the_repair_agent_off_an_open_incident_needs_the_owner() -> None:
    bad = run(1, V.QUARANTINED, 4)
    open_ = (_incident(IncidentState.OPEN),)
    assert only(facts(bad, incidents=open_, healer_enabled=False)).needs
    assert (
        only(facts(incidents=open_, healer_enabled=False)).what
        == "the daily collection needs a repair"
    )


def test_a_healed_incident_is_resolved_with_its_runs() -> None:
    healed = (_incident(IncidentState.HEALED, closed=AT - 2 * HOUR),)
    good = run(3, V.PUBLISHABLE, 3)
    problem = only(facts(run(1, V.QUARANTINED, 5), good, incidents=healed))
    assert (problem.ended, problem.needs) == (AT - 2 * HOUR, False)


def test_a_healed_incident_without_a_run_of_its_time_says_what_was_wrong() -> None:
    healed = (_incident(IncidentState.HEALED, closed=AT - 2 * HOUR),)
    long_ago = run(1, V.QUARANTINED, 90, reason=NOT_FETCHED), run(2, V.PUBLISHABLE, 80)
    problem = only(facts(*long_ago, incidents=healed))
    assert problem.what == "the daily collection needed a repair" and problem.resolved
    assert problem.text == (
        "18,447 of 56,803 documents could not be downloaded. "
        "It works again: a later run was published."
    )
    assert only(facts(incidents=healed)).text.startswith("It works again")


# --- alerts ------------------------------------------------------------------------ #


@pytest.mark.parametrize(
    ("verdict", "rule"),
    [
        (V.HELD, "run held for review"),
        (V.QUARANTINED, "run quarantined"),
        (V.BLOCKED, "source blocked"),
        (V.QUARANTINED, "source stale"),
    ],
)
def test_the_alert_about_a_run_adds_nothing(verdict: RunVerdict, rule: str) -> None:
    fired = alert(rule, 3.9, source="daily")
    assert only(facts(run(1, verdict, 4), alerts=(fired,))).runs == {1}
    # Without the run it is a problem of its own: nothing is left out.
    assert only(facts(alerts=(fired,))).name == "Dutch laws"
    assert len(problems(facts(run(1, verdict, 4, source="eu"), alerts=(fired,)))) == 2


def test_the_alert_of_another_time_is_a_problem_of_its_own() -> None:
    held = run(1, V.PUBLISHABLE, 20, released=True, published=AT - 19 * HOUR)
    assert (
        len(problems(facts(held, alerts=(alert("run held for review", 3, source="daily"),)))) == 2
    )


def test_a_closed_portal_is_there_once() -> None:
    closed = (ClosedPortal(HOST, AT - 4 * HOUR),)
    fired = (alert("portal closed", 4, portal=HOST),)
    assert only(facts(closed=closed, alerts=fired)).command == lawc("rates", "show", HOST)
    assert only(facts(run(1, V.BLOCKED, 4), closed=closed, alerts=fired)).runs == {1}
    ended = only(facts(alerts=(alert("portal closed", 4, 2, exported_host=HOST),)))
    assert (ended.name, ended.resolved) == ("Dutch laws", True)


def test_a_trial_that_ended_shows_the_page_of_its_portal() -> None:
    problem = only(facts(alerts=(alert("trial of a rate finished", 4, portal=HOST),)))
    assert problem.command == lawc("rates", "show", HOST)


def test_the_alerts_about_an_incident_or_a_document_add_nothing() -> None:
    fired = (
        alert("incident unhealed", 4, source="daily"),
        alert("published without documents", 4, 1, source="daily"),
    )
    found = facts(
        alerts=fired,
        incidents=(_incident(IncidentState.UNHEALED),),
        missing=(_document("stcrt-1", 4),),
    )
    assert [problem.what for problem in problems(found)] == [
        "the daily collection needs a repair",
        "1 document missing",
    ]


def test_the_end_of_the_alert_does_not_say_that_the_document_came() -> None:
    fired = (alert("published without documents", 4, 1, source="daily"),)
    assert not only(facts(alerts=fired, missing=(_document("stcrt-1", 4),))).resolved


def test_an_alert_with_a_rule_that_is_not_known_here_needs_the_owner() -> None:
    other = only(facts(alerts=(AlertFact("Some <new> rule", {}, AT - HOUR, None),)))
    assert other.what == "alert “Some <new> rule”" and other.needs
    assert "Open Grafana" in other.text
    down = AlertFact("Scrape target down", {"role": "api"}, AT - HOUR, None, 3)
    problem = only(facts(alerts=(down,)))
    assert (problem.name, problem.needs) == ("Server", True)
    assert problem.what == "no answer from the website and the API (3 times)"


def test_every_rule_we_have_has_words_here() -> None:
    titles = {
        rule["title"].removeprefix("law-collector: ")
        for name in ("health", "healer")
        for group in json.loads(
            (REPO / "deploy" / "grafana" / "alerts" / f"{name}.json").read_text(encoding="utf-8")
        )["groups"]
        for rule in group["rules"]
    }
    assert titles == set(RULES)


def test_what_needs_the_owner_comes_first_and_the_newest_first() -> None:
    found = problems(
        facts(
            run(1, V.HELD, 50),
            run(2, V.QUARANTINED, 6),
            run(3, V.PUBLISHABLE, 5),
            missing=(_document("stcrt-1", 90),),
            alerts=(alert("portals not read", 2),),
        )
    )
    assert [problem.what for problem in found] == [
        "the worker does not say which portals are closed",
        "daily run held for review",
        "1 document missing",
        "daily run rejected",
    ]

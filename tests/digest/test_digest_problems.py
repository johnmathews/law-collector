"""What counts as a problem, when it is resolved, and that each is in the email once."""

import json
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from lawc.db.models import RunKind, RunStatus, RunVerdict
from lawc.db.models.healer import IncidentState
from lawc.digest.commands import backfill, close, correct, lawc, reread
from lawc.digest.facts import (
    SOME,
    AlertFact,
    ClosedPortal,
    Facts,
    GoingOn,
    IncidentFact,
    MissedRun,
    MissingDocument,
    RunFact,
    SourceInfo,
    Why,
)
from lawc.digest.names import Named
from lawc.digest.problems import RULES, SERVER_RULES, Fault, Problem, problems
from lawc.pipeline.batch import OverFirstBatch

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
    assert problem.text.startswith("3 of 37 documents are not the same as the portal says")


def test_a_later_run_does_not_resolve_a_held_one_unless_it_read_the_same_days() -> None:
    held, later = run(1, V.HELD, 30), run(2, V.PUBLISHABLE, 4)
    assert only(facts(held, later)).needs
    overtaken = run(1, V.HELD, 30, overtaken_by=2)
    problem = only(facts(overtaken, later))
    assert problem.ended == later.published
    assert problem.solved == "A later run was published."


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
    assert not only(facts(bad)).resolved
    backfill = run(2, V.PUBLISHABLE, 3, kind=K.BACKFILL)
    assert not only(facts(bad, backfill)).resolved  # it does not do the daily run's work
    good = run(3, V.PUBLISHABLE, 3.75, kind=K.MANUAL)
    problem = only(facts(bad, good))
    assert problem.ended == good.published and not problem.needs
    assert "secret-looking" not in problem.text


def test_a_silent_portal_is_named_with_the_number_of_requests() -> None:
    silent = {"silent_host": "portal.example", "silent_requests": 5}
    reason = BROKEN_OFF.replace("FetchFailedError", "NoAnswerError")
    bad = run(1, V.QUARANTINED, 4.25, status=RunStatus.FAILED, reason=reason, **silent)
    problem = only(facts(bad))
    assert problem.what == "daily run failed"
    assert problem.wrong == ("The run stopped after 5 requests in a row without a good answer.",)
    assert problem.fault is Fault.PORTAL
    assert problem.because == "portal.example gave an error or did not answer."


def test_only_a_run_that_did_its_work_resolves_a_backfill() -> None:
    again = "daily --route events --from 2020-01-01 --to 2020-12-31"
    bad = run(1, V.QUARANTINED, 40, kind=K.BACKFILL, reason=NOT_FETCHED, again=again)
    others = (run(2, V.PUBLISHABLE, 5, kind=K.BACKFILL), run(3, V.PUBLISHABLE, 4))
    problem = only(facts(bad, *others))
    assert problem.needs and not problem.daily
    assert problem.command == backfill(again)
    redone = replace(bad, redone_by=(2,))
    resolved = only(facts(redone, *others))
    assert resolved.ended == AT - 5 * HOUR
    assert resolved.solved == "A later run did the same work."
    # Itself rejected, and then its files were read again.
    second = run(2, V.QUARANTINED, 5, kind=K.BACKFILL)
    third = run(3, V.PUBLISHABLE, 4, kind=K.BACKFILL, rereads=2, whole=True)
    assert all(p.resolved for p in problems(facts(redone, second, third)))
    assert problem.text.startswith("18,447 of 56,803 documents could not be downloaded.")


def test_a_rejected_run_is_resolved_when_all_its_files_are_read_again() -> None:
    first = run(1, V.QUARANTINED, 40, kind=K.BACKFILL, again="x")
    part = run(2, V.PUBLISHABLE, 30, kind=K.BACKFILL, rereads=1)
    assert only(facts(first, part)).command == backfill("x")  # the rest is still not there
    every = run(3, V.PUBLISHABLE, 5, kind=K.BACKFILL, rereads=1, whole=True)
    problem = only(facts(first, part, every))
    assert (problem.what, problem.ended) == ("one-time collection rejected", every.published)
    assert problem.text.endswith("Its files were all read again and published.")
    # The portal had refused it: what it has of it is read again as well.
    refused = replace(first, verdict=V.BLOCKED)
    assert not only(facts(refused, part)).resolved
    done = only(facts(refused, every))
    assert done.resolved and done.what == "one-time collection refused by the portal"


def test_a_second_reading_is_in_the_line_of_the_run_that_it_reads() -> None:
    first = run(1, V.QUARANTINED, 90, kind=K.BACKFILL, again="x")
    bad = run(2, V.QUARANTINED, 20, kind=K.BACKFILL, rereads=1, whole=True)
    fired = alert("run quarantined", 19.9, source="daily")
    problem = only(facts(first, bad, alerts=(fired,)))
    assert problem.needs and problem.command == backfill("x") and problem.began == first.ended
    assert "Run 2 read its files again and was not published either." in problem.text
    good = run(3, V.PUBLISHABLE, 5, kind=K.BACKFILL, rereads=1, whole=True)
    assert only(facts(first, bad, good)).ended == good.published
    # Its work was done by another before: the last thing that happened is in the email.
    redone = replace(first, redone_by=(9,)), run(9, V.PUBLISHABLE, 60, kind=K.BACKFILL)
    assert only(facts(*redone, bad)).ended == bad.ended
    held = run(4, V.HELD, 4, kind=K.BACKFILL, rereads=1, whole=True)
    waiting = only(
        facts(first, bad, held, alerts=(alert("run held for review", 4, source="daily"),))
    )
    assert waiting.command == lawc("release", "4") and "Run 4 read its files" in waiting.text


def test_a_second_reading_of_a_published_run_has_a_line_of_its_own() -> None:
    first = run(1, V.PUBLISHABLE, 90, kind=K.BACKFILL)
    bad = run(2, V.QUARANTINED, 20, kind=K.BACKFILL, rereads=1)
    problem = only(facts(first, bad))
    assert problem.what == "second reading of stored files rejected"
    assert problem.needs and problem.command == reread("daily", 1, whole=False)
    assert only(facts(first, bad, replace(bad, id=3, published=AT - HOUR))).resolved
    other = run(3, V.PUBLISHABLE, 4, kind=K.BACKFILL)
    assert only(facts(first, bad, other)).needs


def test_reading_one_run_again_does_not_resolve_a_later_one() -> None:
    old = run(1, V.QUARANTINED, 90, kind=K.BACKFILL)
    bad = run(2, V.QUARANTINED, 20, kind=K.BACKFILL)
    again = run(3, V.PUBLISHABLE, 5, kind=K.BACKFILL, rereads=1, whole=True)
    assert [p.resolved for p in problems(facts(old, bad, again))] == [False, True]


def test_a_killed_backfill_that_was_started_again_is_for_the_owner_to_judge() -> None:
    killed = run(16, None, 90, kind=K.BACKFILL, status=RunStatus.FAILED, met=(40, 98_556, 98_592))
    later = run(40, V.PUBLISHABLE, 5, kind=K.BACKFILL)
    problem = only(facts(killed, later))
    assert problem.needs and problem.command == lawc("runs", "cancel", "16")
    assert problem.text.endswith(
        "It is not recorded what run 16 had to collect. Run 40 met 98,556 of its 98,592 files. "
        "If that was all its work, close it:"
    )
    going = (GoingOn("daily", K.SCHEDULED, AT - HOUR),)
    busy = only(facts(killed, later, going_on=going))
    assert not busy.needs and "the next email says what to do about this one" in busy.now
    others = [run(n, None, 60 - n, kind=K.BACKFILL, status=RunStatus.FAILED) for n in (45, 46)]
    assert len(problems(facts(killed, later, *others))) == 2
    # Each is told, also while there is nothing to type.
    second = replace(killed, id=50, met=(51, 9, 10))
    assert len(problems(facts(killed, second, later, going_on=going))) == 2


def test_a_backfill_that_was_killed_is_closed_by_the_owner() -> None:
    # It stores neither its route nor its days, so no later run can be shown to have done its work.
    killed = [run(n, None, 40 - n, kind=K.BACKFILL, status=RunStatus.FAILED) for n in (45, 46, 47)]
    good = run(51, V.PUBLISHABLE, 4, kind=K.BACKFILL)
    one = only(facts(killed[0], good))
    assert one.needs and one.command == lawc("runs", "cancel", "45")
    assert "not recorded what run 45 had to collect" in one.text
    every = only(facts(*killed, good))
    assert every.what == "run started by hand stopped halfway (3 times)"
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
    assert problem.command == backfill("daily --from DATE --to DATE")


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
def test_a_killed_run_needs_nobody_while_its_source_is_busy(kind: RunKind) -> None:
    """It cannot be closed then. On 2 January 2027 the run that was going on did its work again,
    and the email told the owner to wait, in red."""
    killed = [run(n, None, 40 - n, kind=K.BACKFILL, status=RunStatus.FAILED) for n in (5, 6)]
    going = (GoingOn("daily", kind, AT - HOUR),)
    for runs in (killed[:1], killed):
        problem = only(facts(*runs, going_on=going))
        assert not problem.needs and "Another run of this source is going on now" in problem.now
        assert problem.now.endswith("about this one." if len(runs) == 1 else "about these.")
    elsewhere = (GoingOn("eu", kind, AT - HOUR),)
    assert only(facts(killed[0], going_on=elsewhere)).command


def test_of_many_killed_runs_three_commands_are_there() -> None:
    killed = [run(n, None, 40 - n, kind=K.BACKFILL, status=RunStatus.FAILED) for n in range(1, 6)]
    problem = only(facts(*killed))
    assert len(problem.command.splitlines()) == 3 and "2 more go the same way" in problem.text


def test_works_that_are_too_many_to_name_are_asked_for() -> None:
    again = f"daily --route sparql --works {SOME}"
    problem = only(facts(run(3, V.QUARANTINED, 4, kind=K.BACKFILL, again=again)))
    assert problem.command == backfill(again) and "in place of ID" in problem.text


def test_backfills_with_other_work_are_not_one_line() -> None:
    both = [run(n, V.QUARANTINED, 9 - n, kind=K.BACKFILL, again=f"x {n}") for n in (1, 2)]
    assert {p.command for p in problems(facts(*both))} == {backfill("x 1"), backfill("x 2")}


def test_a_backfill_that_the_portal_refused_still_has_its_work_to_do() -> None:
    refused = run(1, V.BLOCKED, 30, kind=K.BACKFILL, again="x")
    closed = only(facts(refused, closed=(ClosedPortal(HOST, AT - 30 * HOUR),)))
    assert closed.command == lawc("rates", "show", HOST) and closed.daily
    good = run(2, V.PUBLISHABLE, 4)
    for known in (True, False):
        problem = only(facts(refused, good, closed_known=known))
        assert problem.what == "one-time collection refused by the portal"
        assert problem.command == backfill("x") and problem.needs and not problem.daily
    assert only(facts(replace(refused, redone_by=(2,)), good)).resolved


@pytest.mark.parametrize("verdict", [V.QUARANTINED, V.HELD])
def test_another_correction_does_not_resolve_a_correction(verdict: RunVerdict) -> None:
    correction = run(1, verdict, 40, kind=K.BACKFILL, corrects=True, overtaken_by=2)
    later = run(2, V.PUBLISHABLE, 5, kind=K.BACKFILL, corrects=True)
    problem = only(facts(correction, later))
    assert problem.needs and problem.command == correct("daily")
    assert "Check whether another correction did its work." in problem.text


def test_a_backfill_that_goes_on_says_nothing_about_a_daily_run() -> None:
    going = (GoingOn("daily", K.BACKFILL, AT - HOUR),)
    assert only(facts(run(1, V.QUARANTINED, 4), going_on=going)).needs


def test_everything_that_needs_the_owner_says_what_to_do() -> None:
    needing = {name: rule for name, rule in (RULES | SERVER_RULES).items() if rule.you}
    fired = [
        AlertFact(name, {"source": "daily", "role": "worker"}, AT - HOUR, None) for name in needing
    ]
    found = problems(facts(alerts=tuple(fired)))
    assert len(found) == len(needing)
    for problem in found:
        assert problem.needs and problem.you.endswith(":"), problem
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


def test_what_nobody_needs_can_be_closed() -> None:
    rejected = run(1, V.QUARANTINED, 40, kind=K.BACKFILL, again="x")
    gone = run(2, V.HELD, 40, kind=K.BACKFILL, corrects=True, overtaken_by=9)
    for bad in (rejected, replace(rejected, verdict=V.BLOCKED), run(3, V.HELD, 5), gone):
        problem = only(facts(bad))
        assert problem.other == close(bad.id) and problem.other_text == "If nobody needs it:"
        # `lawc runs close` takes the lock that the run going on holds.
        going = (GoingOn("daily", K.BACKFILL, AT - HOUR),)
        assert only(facts(bad, going_on=going)).other == ""
        closed = replace(bad, closed=AT - 2 * HOUR, closed_why="a trial")
        problem = only(facts(closed))
        assert problem.closed and problem.ended == AT - 2 * HOUR and not problem.needs
        assert problem.text.endswith("Your reason: a trial") and problem.command == ""
        assert problems(facts(replace(closed, closed=SINCE - HOUR))) == []
    # A daily run needs no closing: the next one does its work.
    assert only(facts(run(4, V.QUARANTINED, 5))).other == ""
    # Its work was done before it was closed, and one that was closed is released after all.
    done = replace(rejected, redone_by=(9,), closed=AT - HOUR), run(9, V.PUBLISHABLE, 5)
    assert not only(facts(*done)).closed
    released = run(5, V.PUBLISHABLE, 40, released=True, published=AT - HOUR, closed=AT - 3 * HOUR)
    assert only(facts(released)).text.endswith("You released it.")


@pytest.mark.parametrize(
    ("rule", "verdict"),
    [
        ("run held for review", V.HELD),
        ("run quarantined", V.QUARANTINED),
        ("source blocked", V.BLOCKED),
    ],
)
def test_the_alert_about_a_run_that_was_closed_is_explained(rule: str, verdict: RunVerdict) -> None:
    shut = run(5, verdict, 40, kind=K.BACKFILL, closed=AT - 2 * HOUR, closed_why="a trial")
    fires = (alert(rule, 39, source="daily"),)
    for closed in (AT - 2 * HOUR, SINCE - HOUR):  # in this email, and in an earlier one
        found = problems(facts(replace(shut, closed=closed), alerts=fires))
        (line,) = (problem for problem in found if not problem.resolved)
        assert line.wrong == ("You closed run 5, and its alert still fires.",)
        assert line.now == "The alert stops when a later run is judged."
        assert line.what == "alert about a run that you closed"
        assert not line.needs and line.command == ""
    # A later run that failed too is what the alert is about.
    found = problems(facts(shut, run(6, verdict, 3, kind=K.BACKFILL), alerts=fires))
    assert [problem.runs for problem in found if not problem.resolved] == [{6}]


def test_a_missed_run_waits_for_the_daily_run_that_is_going_on() -> None:
    miss = (MissedRun("daily", AT - 4 * HOUR, None),)
    for kind, needs in ((K.MANUAL, False), (K.BACKFILL, True)):
        going = (GoingOn("daily", kind, AT - HOUR),)
        problem = only(facts(missed=miss, going_on=going))
        assert not problem.resolved and problem.needs is needs


def test_closing_a_second_reading_or_the_run_that_it_reads() -> None:
    first = run(1, V.QUARANTINED, 90, kind=K.BACKFILL, again="x")
    held = run(2, V.HELD, 20, kind=K.BACKFILL, rereads=1, whole=True)
    assert only(facts(first, held)).other.splitlines() == [close(2), close(1)]
    shut = replace(held, closed=AT - HOUR)
    problem = only(facts(first, shut))
    assert problem.command == backfill("x") and "read its files again" not in problem.text


def test_closing_a_run_does_not_hide_a_second_reading_that_is_open() -> None:
    again = {"kind": K.BACKFILL, "rereads": 1, "whole": True}
    for closed in (2, 40):  # after both, and long before the second reading
        first = run(1, V.QUARANTINED, 90, kind=K.BACKFILL, closed=AT - closed * HOUR)
        found = problems(facts(first, run(2, V.HELD, 5, **again)))
        assert [p.runs for p in found if p.closed] == ([{1}] if closed == 2 else [])
        (open_,) = (p for p in found if not p.resolved)
        assert open_.runs == {2} and open_.command == lawc("release", "2")
        assert open_.needs and open_.other == close(2)
        # A later reading of all the files did its work, or a person closes it too.
        done = run(3, V.PUBLISHABLE, 1, **again)
        assert all(p.resolved for p in problems(facts(first, run(2, V.HELD, 5, **again), done)))
        shut = run(2, V.HELD, 5, **again, closed=AT - HOUR)
        assert all(p.resolved for p in problems(facts(first, shut)))
    # So the email names every run to close.
    first = run(1, V.QUARANTINED, 90, kind=K.BACKFILL, again="x")
    bad = [run(n, V.QUARANTINED, 9 - n, **again) for n in (2, 3)]
    assert only(facts(first, *bad)).other.splitlines() == [close(3), close(2), close(1)]
    killed = run(2, None, 5, status=RunStatus.FAILED, **again)
    assert only(facts(first, killed)).other.splitlines() == [lawc("runs", "cancel", "2"), close(1)]


def test_a_daily_run_is_resolved_by_one_that_read_its_first_day_too() -> None:
    old, new = AT - 700 * HOUR, AT - 70 * HOUR
    for verdict in (V.QUARANTINED, V.BLOCKED):
        bad = run(1, verdict, 20, kind=K.MANUAL, since=old)
        daily = run(2, V.PUBLISHABLE, 4, since=new)
        problem = only(facts(bad, daily))
        assert not problem.resolved and problem.needs and "did not read all" in problem.now
        assert problem.command == lawc("run", "daily", "--since", old.isoformat(), "--defer")
        assert problem.other == close(1)
        tried = only(facts(bad, daily, scheduled=frozenset()))  # not collected daily yet
        assert not tried.needs and not tried.other
        assert only(facts(bad, daily, run(3, V.PUBLISHABLE, 2, since=old))).ended == AT - 2 * HOUR
        assert only(facts(bad, replace(daily, since=None))).resolved
        assert only(facts(replace(bad, since=None), daily)).resolved


@pytest.mark.parametrize("how", ["read again", "done again", "the next day"])
def test_a_release_during_the_last_email_is_told_for_what_it_resolved(how: str) -> None:
    out = SINCE - HOUR / 2
    went = {"released": True, "published": out, "documents": 24_000, "kind": K.BACKFILL}
    bad = run(1, V.QUARANTINED, 90, kind=K.BACKFILL)
    if how == "read again":
        went |= {"rereads": 1, "whole": True}
    elif how == "done again":
        bad = replace(bad, redone_by=(2,))
    else:
        bad, went = replace(bad, kind=K.SCHEDULED), went | {"kind": K.SCHEDULED}
    found = problems(facts(bad, run(2, V.PUBLISHABLE, 30, **went)))
    assert {1} in [problem.runs for problem in found] and all(p.resolved for p in found)


def test_a_backfill_whose_publish_died_has_its_work_in_its_row() -> None:
    died = run(1, None, 40, kind=K.BACKFILL, again="x")
    problem = only(facts(died))
    assert problem.command == backfill("x") and "not recorded" not in problem.text
    assert problem.other == lawc("runs", "cancel", "1")


def test_held_corrections_are_released_the_oldest_first() -> None:
    reason = "{} of 46900 published works changed or withdrawn (2%): a person looks first"
    held = [
        run(n, V.HELD, 10 - n, kind=K.BACKFILL, corrects=True, reason=reason.format(n * 1000))
        for n in (1, 2, 3)
    ]
    problem = only(facts(*held))
    assert problem.what == "correction of published documents held for review (3 times)"
    assert problem.command.splitlines() == [lawc("release", n) for n in "123"]
    assert problem.wrong == (
        "3 corrections wait:",
        "Run 1 changes 1,000 documents.",
        "Run 2 changes 2,000 documents.",
        "Run 3 changes 3,000 documents.",
    )
    assert problem.you == (
        "Look at the changes of each, then release them in this order. After a newer one, an "
        "older one is refused:"
    )
    assert problem.other == close(1) and "This closes the first" in problem.other_text
    late = run(9, V.HELD, 5, kind=K.BACKFILL, corrects=True, overtaken_by=10)
    assert len(problems(facts(*held, late))) == 2  # that one can no longer be released


def test_a_release_that_went_on_during_the_last_email_is_told() -> None:
    def released(documents: int) -> RunFact:
        """It started ten minutes before the last email."""
        out = SINCE - HOUR / 6
        return run(1, V.PUBLISHABLE, 30, released=True, published=out, documents=documents)

    problem = only(facts(released(14_666)))
    assert problem.ended == SINCE - HOUR / 6 and problem.text.endswith("You released it.")
    assert problems(facts(released(37))) == []  # done in seconds, so the last one had it


@pytest.mark.parametrize("verdict", [V.HELD, V.QUARANTINED, V.BLOCKED])
@pytest.mark.parametrize("kind", [K.SCHEDULED, K.BACKFILL])
def test_an_alert_that_starts_again_later_is_about_the_same_run(
    verdict: RunVerdict, kind: RunKind
) -> None:
    rule = {V.HELD: "run held for review", V.QUARANTINED: "run quarantined"}.get(
        verdict, "source blocked"
    )
    fired = (alert(rule, 20, source="daily"),)
    assert only(facts(run(1, verdict, 76, kind=kind, again="x"), alerts=fired)).runs == {1}
    newer = run(2, V.PUBLISHABLE, 30, kind=K.BACKFILL)
    # A held run still waits. Any other alert is then about something else.
    found = problems(facts(run(1, verdict, 76, kind=kind, again="x"), newer, alerts=fired))
    assert len(found) == (1 if verdict is V.HELD else 2)


def test_a_run_that_did_not_read_all_days_resolves_no_other() -> None:
    late = run(2, V.PUBLISHABLE, 3, kind=K.MANUAL, late=True)
    for bad in (run(1, V.QUARANTINED, 4), run(1, V.BLOCKED, 4)):
        assert not only(facts(bad, late)).resolved
        assert only(facts(bad, late, run(3, V.PUBLISHABLE, 2))).ended == AT - 2 * HOUR
    cancelled = run(1, None, 4, status=RunStatus.CANCELLED)
    assert not only(facts(cancelled, late)).resolved


def test_a_refused_daily_run_is_resolved_by_a_daily_run() -> None:
    refused = run(1, V.BLOCKED, 24.5)
    other = run(2, V.PUBLISHABLE, 3, kind=K.BACKFILL)
    assert not only(facts(refused, other)).resolved  # the portal answers, but the day is not here
    problem = only(facts(refused, other, run(3, V.PUBLISHABLE, 2)))
    assert (problem.what, problem.ended) == ("the portal refused access", AT - 2 * HOUR)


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
            "The portal used a new version of its file format.",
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
            "Nothing of this run is published. Our software.",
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


OVER = OverFirstBatch("daily", run_id=8, works=1201, limit=200, batch_run=7).reason


def test_a_new_source_over_its_first_batch_says_what_the_owner_has_to_do() -> None:
    """`lawc release` refuses the run until the batch is released, so the email does not ask for
    it. It gives the page with the checklist and the command."""
    waiting = facts(run(8, V.HELD, 4, reason=OVER))
    problem = only(waiting)
    assert (problem.name, problem.what) == ("Dutch laws", "daily run held for review")
    assert problem.needs and not problem.resolved
    over = (
        "With this run the source would have 1,201 documents. It may have at most 200 until its "
        "first batch is released."
    )
    assert problem.wrong == (over,) and problem.fault is Fault.NOBODY
    assert problem.you == (
        "Check its documents, then release the first batch. What to check, and how to release:"
    )
    assert problem.command.endswith("docs/operations.md#25-the-first-batch-of-a-new-source")
    runbook = (REPO / "docs" / "operations.md").read_text(encoding="utf-8")
    assert "\n### 2.5 The first batch of a new source\n" in runbook

    problem = only(replace(waiting, batch_released=frozenset({"daily"})))
    assert problem.command == lawc("release", "8")
    assert problem.wrong == (over,)
    assert problem.you == (
        "You have released its first batch. Look at the changes of this run, then release it too:"
    )
    assert problem.other == close(8)

    done = replace(waiting.runs[0], verdict=V.PUBLISHABLE, released=True, published=AT - HOUR)
    assert only(facts(done)).text.endswith("You released it.")


def test_a_reason_without_numbers_leaves_the_sentence_out() -> None:
    reason = "of the fetched documents, some are unverified"
    (said,) = only(facts(run(1, V.HELD, 4, reason=reason))).wrong
    assert said == "Nothing of this run is published."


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


def _document(name: str, ago: float, arrived: float | None = None, **more: Any) -> MissingDocument:
    came = None if arrived is None else AT - arrived * HOUR
    return MissingDocument("daily", name, AT - ago * HOUR, Why.UNREADABLE, arrived=came, **more)


def _lines(problem: Problem) -> list[str]:
    return [f"{line.named.name}: {line.text}".rstrip(": ") for line in problem.about]


def test_a_missing_document_stays_until_it_is_there() -> None:
    first = only(facts(missing=(_document("stcrt-1", 4),)))
    assert first.what == "1 document missing" and _lines(first) == ["stcrt-1"]
    later = only(facts(missing=(_document("stcrt-1", 400),)))
    assert not later.resolved and later.about == first.about
    came = only(facts(missing=(_document("stcrt-1", 400, 2),)))
    assert came.resolved and _lines(came) == ["stcrt-1: we have it now."]
    assert came.solved == "It came in."
    assert problems(facts(missing=(_document("stcrt-1", 400, 30),))) == []


def test_a_newer_version_that_failed_has_a_line_of_its_own() -> None:
    day: dict[str, Any] = {"version": date(2026, 11, 1), "have": (("nl", date(2020, 1, 1)),)}
    older = replace(_document("law-1", 4, **day), newer=True)
    found = problems(facts(missing=(older, _document("law-2", 5))))
    assert [(p.what, _lines(p)) for p in found] == [
        (
            "a newer version of 1 document is missing",
            [
                "law-1: the version of 1 November 2026. "
                "The newest version that we have is of 1 January 2020."
            ],
        ),
        ("1 document missing", ["law-2"]),
    ]
    came = replace(older, arrived=AT - HOUR)
    came_problem = only(facts(missing=(came,)))
    assert came_problem.what == "a newer version of 1 document was missing"
    assert _lines(came_problem) == ["law-1: we have the version of 1 November 2026 now."]
    both = only(facts(missing=(older, replace(older, document="law-3"))))
    assert both.what == "newer versions of 2 documents are missing"


@pytest.mark.parametrize(
    ("why", "came"),
    [
        (Why.NOT_DELIVERED, "was downloaded again."),
        (Why.UNKNOWN, "was downloaded again."),
        (Why.UNREADABLE, "was read again."),
        (Why.TOO_LARGE, "was read again."),
        (Why.REMOVED, "was read again."),
        (Why.NOT_LISTED, "was downloaded again."),
    ],
)
def test_of_a_document_that_we_have_little_is_known(why: Why, came: str) -> None:
    """That it was listed again says nothing about its text."""
    item = replace(_document("stcrt-1", 4, held=True, asked=True), why=why)
    problem = only(facts(missing=(item,)))
    assert problem.what == "1 document may have changed"
    assert _lines(problem) == ["stcrt-1: may have changed."]
    # What a next run asks for is known only of a document that we do not have.
    assert "daily run" not in problem.now
    back = only(facts(missing=(replace(item, arrived=AT - HOUR),)))
    assert back.resolved and _lines(back) == [f"stcrt-1: {came}"]


def test_of_a_law_that_we_have_in_part_the_rest_is_missing() -> None:
    law: dict[str, Any] = {"law": "law-1", "version": date(2026, 11, 1), "asked": True}
    law["have"] = (("en", date(2026, 11, 1)),)
    ours = replace(_document("a", 4, held=True, language="en", **law), why=Why.UNKNOWN)
    other = replace(ours, document="b", language="de", held=False)
    for documents in ((ours, other), (other, ours)):
        problem = only(facts(missing=documents))
        assert problem.what == "1 document missing"
        assert _lines(problem) == ["law-1: the version of 1 November 2026 in 2 languages."]


def test_a_day_is_named_only_when_all_have_one() -> None:
    law: dict[str, Any] = {"law": "law-1"}
    day = date(2026, 11, 1)
    dated, undated = _document("a", 4, version=day, **law), _document("b", 4, **law)
    assert _lines(only(facts(missing=(dated, undated)))) == ["law-1"]
    (line,) = _lines(only(facts(missing=(dated, replace(dated, document="c")))))
    assert line == "law-1: some versions, the newest of 1 November 2026."


def test_a_law_is_one_line_in_all_its_languages_and_versions() -> None:
    """The four documents of 1 January 2027: one law in four languages."""
    law: dict[str, Any] = {"law": "law-1", "named": Named("Regulation 1", "https://x.test")}
    new, old = date(2027, 1, 29), date(2008, 4, 10)
    have = tuple((language, old) for language in ("de", "en", "fr", "nl"))
    four = tuple(
        replace(
            _document(
                f"{language}-new", 4, language=language, version=new, newer=True, have=have, **law
            ),
            why=Why.TOO_LARGE,
        )
        for language in ("nl", "en", "de", "fr")
    )
    problem = only(facts(missing=four))
    assert problem.what == "a newer version of 1 document is missing"
    assert _lines(problem) == [
        "Regulation 1: the version of 29 January 2027 in 4 languages. "
        "The newest version that we have is of 10 April 2008."
    ]
    assert problem.about[0].named.url == "https://x.test"
    more = replace(four[0], document="nl-next", version=date(2027, 3, 1))
    (line,) = _lines(only(facts(missing=(*four, more))))
    assert line.startswith("Regulation 1: 2 versions in 4 languages, the newest of 1 March 2027. ")
    (line,) = _lines(only(facts(missing=four[:1])))
    assert line.startswith("Regulation 1: the version of 29 January 2027 in Dutch. ")
    came = tuple(replace(item, arrived=AT - HOUR) for item in four)
    (line,) = _lines(only(facts(missing=came)))
    assert line == "Regulation 1: we have the version of 29 January 2027 in 4 languages now."
    came = tuple(replace(item, arrived=AT - HOUR) for item in (*four, more))
    (line,) = _lines(only(facts(missing=came)))
    newest = "2 versions in 4 languages, the newest of 1 March 2027"
    assert line == f"Regulation 1: we have {newest} now."


def test_of_many_laws_ten_have_a_line() -> None:
    documents = tuple(_document(f"doc-{n}", 4) for n in range(1200))
    problem = only(facts(missing=documents))
    assert problem.what == "1,200 documents missing" and len(problem.about) == 10
    assert problem.wrong == () and problem.more == "And 1,190 more."


@pytest.mark.parametrize(
    ("reasons", "fault", "because", "needs"),
    [
        ([Why.TOO_LARGE], Fault.OURS, "larger than our reader can take", True),
        ([Why.REMOVED], Fault.OURS, "marks removed or new passages", False),
        ([Why.UNREADABLE], Fault.OURS, "our reader cannot read it", True),
        ([Why.NOT_DELIVERED], Fault.PORTAL, "did not send the file", False),
        ([Why.NOT_LISTED], Fault.PORTAL, "listed the document once", False),
        ([Why.UNKNOWN], Fault.UNCLEAR, "The cause is not recorded", True),
        # Of more than one reason, what is true of all of them.
        ([Why.TOO_LARGE, Why.UNREADABLE], Fault.OURS, "our reader cannot read it", True),
        ([Why.TOO_LARGE, Why.NOT_DELIVERED], Fault.UNCLEAR, "The cause is not recorded", True),
    ],
)
def test_a_missing_document_says_whose_fault_it_is(
    reasons: list[Why], fault: Fault, because: str, needs: bool
) -> None:
    """A fault of ours that nobody works on needs the owner (their choice of 2 January 2027)."""
    missing = tuple(
        replace(_document(str(number), 4, law="law-1"), why=why)
        for number, why in enumerate(reasons)
    )
    problem = only(facts(missing=missing))
    assert problem.fault is fault and because in problem.because
    assert problem.needs is needs


def test_documents_that_are_missing_for_another_reason_are_another_problem() -> None:
    """Each reason has its own answers."""
    lost = replace(_document("law-2", 5), why=Why.NOT_DELIVERED)
    found = problems(facts(missing=(_document("law-1", 4), lost, replace(lost, document="law-3"))))
    assert [(p.what, p.fault) for p in found] == [
        ("1 document missing", Fault.OURS),
        ("2 documents missing", Fault.PORTAL),
    ]
    assert found[1].now == "They come in when the portal lists them again."


def test_a_file_refused_before_the_reader_could_show_removed_passages_needs_nobody() -> None:
    item = replace(_document("a", 4), why=Why.REMOVED)
    problem = only(facts(missing=(item,)))
    assert not problem.needs
    assert problem.now == (
        "Our reader can show them now. The document comes in when we collect it again."
    )
    two = only(facts(missing=(item, replace(item, document="b", law="law-2"))))
    assert two.now.endswith("The documents come in when we collect them again.")


def test_the_size_of_a_file_is_told_beside_our_limit() -> None:
    law: dict[str, Any] = {"law": "law-1", "size": (78_450_389, 33_554_432)}
    one = replace(_document("a", 4, language="nl", **law), why=Why.TOO_LARGE)
    assert only(facts(missing=(one,))).because == ("The file is 78 MB. Our reader stops at 34 MB.")
    # Not when one of them has no size, or when there is more than one law.
    unknown = replace(one, document="b", language="en", size=None)
    other = replace(one, document="c", law="law-2")
    for more in (unknown, other):
        because = only(facts(missing=(one, more))).because
        assert because == "The file is larger than our reader can take."


@pytest.mark.parametrize(
    ("bad", "fault", "needs"),
    [
        ({"reason": BROKEN_OFF, "unreachable": True}, Fault.PORTAL, False),
        # On 2 January 2027 most of such failures were ours: an empty answer is a good one there.
        ({"reason": NOT_FETCHED}, Fault.UNCLEAR, True),
        ({"verdict": None, "status": RunStatus.FAILED}, Fault.UNCLEAR, False),
        ({"reason": BROKEN_OFF}, Fault.UNCLEAR, True),
        ({"reason": "could not compute the change set: x"}, Fault.OURS, True),
        ({"reason": "something new"}, Fault.UNCLEAR, True),
    ],
    ids=["no answer", "not fetched", "cut off", "an error", "not published", "a new reason"],
)
def test_a_daily_run_needs_the_owner_when_the_next_can_fail_in_the_same_way(
    bad: dict[str, Any], fault: Fault, needs: bool
) -> None:
    failed = replace(run(1, V.QUARANTINED, 4), **bad)
    problem = only(facts(failed))
    assert (problem.fault, problem.needs) == (fault, needs)
    assert problem.now.startswith("The next daily run tries again")
    assert ("can fail in the same way" in problem.now) is needs


def test_every_open_problem_has_its_answers_and_a_solved_one_says_how() -> None:
    """What is wrong, whose fault it is and what happens now. What the owner does is empty only
    when they do nothing, and a command never stands without words."""
    rules = [
        AlertFact(name, {"source": "daily", "role": "worker"}, AT - HOUR, end)
        for name in RULES | SERVER_RULES
        for end in (None, AT - HOUR / 2)
    ]
    runs = [
        facts(run(1, verdict, 4, kind=kind, status=status, reason=reason), scheduled=scheduled)
        for verdict in (V.HELD, V.QUARANTINED, V.BLOCKED, None)
        for kind in (K.SCHEDULED, K.BACKFILL)
        for status in (RunStatus.SUCCEEDED, RunStatus.FAILED)
        for reason in (None, NOT_FETCHED, UNVERIFIED, BROKEN_OFF)
        for scheduled in (frozenset({"daily"}), frozenset[str]())
    ]
    lost = [_document("a", 4), _document("b", 4, 1), _document("c", 4, held=True)]
    days = [
        *runs,
        *(facts(alerts=(rule,)) for rule in rules),
        *(facts(missing=(replace(item, why=why),)) for item in lost for why in Why),
        *(
            facts(incidents=(_incident(state),), healer_enabled=on)
            for state in IncidentState
            if state is not IncidentState.HEALED
            for on in (True, False)
        ),
        facts(missed=(MissedRun("daily", AT - 4 * HOUR, None),)),
        facts(closed=(ClosedPortal(HOST, AT - 4 * HOUR),)),
        facts(missing_known=False),
    ]
    seen = [problem for day in days for problem in problems(day)]
    assert len(seen) > 150
    for problem in seen:
        assert any(problem.wrong) or problem.about, problem
        assert problem.because, problem
        if problem.resolved:
            assert problem.solved and not problem.needs, problem
            continue
        assert problem.now and problem.needs is bool(problem.you), problem
        assert problem.you or not (problem.command or problem.other), problem


def test_the_id_of_a_document_cannot_be_long_or_steer_anything() -> None:
    (text,) = _lines(only(facts(missing=(_document("a\n\x1b[31m" + "b" * 500, 4),))))
    assert "\n" not in text and "\x1b" not in text and len(text) < 160


# --- incidents --------------------------------------------------------------------- #


def _incident(state: IncidentState, **more: Any) -> IncidentFact:
    return IncidentFact("k", "daily", state, 1, 2, AT - 5 * HOUR, **more)


@pytest.mark.parametrize(
    ("state", "needs", "says"),
    [
        (IncidentState.OPEN, False, "not started yet"),
        (IncidentState.INVESTIGATING, False, "is working on it"),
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


def test_with_the_repair_agent_off_nothing_is_started_on() -> None:
    begun = (_incident(IncidentState.INVESTIGATING),)
    problem = only(facts(run(1, V.QUARANTINED, 4), incidents=begun, healer_enabled=False))
    assert problem.needs and problem.command == lawc("run", "daily", "--defer")
    assert "The repair agent is off" in problem.text


def test_a_backfill_keeps_its_line_beside_an_incident() -> None:
    runs = (
        run(1, V.QUARANTINED, 28),
        run(2, V.QUARANTINED, 20, kind=K.BACKFILL, again="x"),
        run(3, V.QUARANTINED, 4),
    )
    begun = replace(_incident(IncidentState.INVESTIGATING), run_id=1, last_run_id=3)
    found = problems(facts(*runs, incidents=(begun,)))
    assert [(p.what, p.needs) for p in found] == [
        ("one-time collection rejected", True),
        ("daily run rejected (2 times)", False),
    ]
    healed = replace(begun, state=IncidentState.HEALED, last_run_id=4, closed=AT - HOUR)
    found = problems(facts(*runs, run(4, V.PUBLISHABLE, 1), incidents=(healed,)))
    assert [(p.what, p.resolved) for p in found] == [
        ("one-time collection rejected", False),
        ("daily run rejected (2 times)", True),
    ]
    # One that is still open is not in the line of an incident that is closed.
    found = problems(facts(*runs, incidents=(healed,)))
    assert [p.resolved for p in found] == [False, False, True]
    assert all("later run was published" not in p.text for p in found[:2])


@pytest.mark.parametrize(("began", "ended"), [(27.9, 23.8), (23.9, 20)])
def test_an_alert_that_ended_today_is_told_when_its_run_is_of_yesterday(
    began: float, ended: float
) -> None:
    runs = run(1, V.QUARANTINED, 28), run(2, V.PUBLISHABLE, 24.2)
    fired = (alert("run quarantined", began, ended, source="daily"),)
    problem = only(facts(*runs, alerts=fired))
    assert (problem.ended, problem.needs) == (AT - ended * HOUR, False)


def test_nothing_published_for_days_is_not_about_an_old_held_run() -> None:
    held, last = run(1, V.HELD, 24 * 9), run(2, V.PUBLISHABLE, 52)
    cancelled = [run(n, None, a, status=RunStatus.CANCELLED) for n, a in ((3, 28), (4, 4))]
    refused = [run(n, V.BLOCKED, a) for n, a in ((3, 28), (4, 4))]
    for since in (cancelled, refused):
        stale = (alert("source stale", 12, source="daily"),)
        whats = [p.what for p in problems(facts(held, last, *since, alerts=stale))]
        assert RULES["source stale"].what in whats
    ended = (alert("source stale", 12, 2, source="daily"),)
    assert len(problems(facts(held, last, alerts=ended))) == 2
    assert only(facts(run(1, V.HELD, 50), alerts=(alert("source stale", 12, source="daily"),)))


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
        "18,447 of 56,803 documents could not be downloaded. A later run was published."
    )
    assert only(facts(incidents=healed)).solved == "A later run was published."
    backfill = replace(long_ago[0], kind=K.BACKFILL, redone_by=(2,)), long_ago[1]
    problem = only(facts(*backfill, incidents=healed))
    assert problem.what == "the one-time collection needed a repair"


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
    lost = replace(_document("stcrt-1", 4), why=Why.NOT_DELIVERED)
    found = facts(alerts=fired, incidents=(_incident(IncidentState.UNHEALED),), missing=(lost,))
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
            missing=(replace(_document("stcrt-1", 90), why=Why.NOT_DELIVERED),),
            alerts=(alert("portals not read", 2),),
        )
    )
    assert [problem.what for problem in found] == [
        "the worker does not say which portals are closed",
        "daily run held for review",
        "1 document missing",
        "daily run rejected",
    ]

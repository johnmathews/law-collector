"""An alert that fires now is never hidden: over every mix of what a day can hold, it has a line
that is not resolved and that is about the same thing."""

import time
from itertools import product
from typing import TYPE_CHECKING, Any

import pytest

from lawc.db.models import RunKind, RunStatus, RunVerdict
from lawc.db.models.healer import IncidentState
from lawc.digest.commands import backfill, close, lawc
from lawc.digest.facts import (
    ClosedPortal,
    Facts,
    GoingOn,
    IncidentFact,
    MissingDocument,
    RunFact,
    SourceInfo,
    Why,
)
from lawc.digest.problems import RULES, Problem, problems

if TYPE_CHECKING:
    from tests.digest.digest_helpers import AT, HOST, HOUR, alert, facts, run
else:  # pytest puts this folder on the path, not the repository
    from digest_helpers import AT, HOST, HOUR, alert, facts, run

V, K, S = RunVerdict, RunKind, IncidentState

RUNS: dict[str, tuple[RunFact, ...]] = {
    "none": (),
    "blocked": (run(1, V.BLOCKED, 4),),
    "blocked, then an old run was read again": (
        run(1, V.BLOCKED, 4),
        run(2, V.PUBLISHABLE, 2, kind=K.BACKFILL, rereads=0),
    ),
    "blocked, then a correction": (
        run(1, V.BLOCKED, 4),
        run(2, V.PUBLISHABLE, 2, kind=K.BACKFILL, corrects=True),
    ),
    "blocked, then published": (run(1, V.BLOCKED, 4), run(2, V.PUBLISHABLE, 2)),
    "rejected": (run(1, V.QUARANTINED, 4),),
    "rejected, then published": (run(1, V.QUARANTINED, 4), run(2, V.PUBLISHABLE, 2)),
    "an old backfill rejected": (
        run(1, V.QUARANTINED, 90, kind=K.BACKFILL),
        run(2, V.PUBLISHABLE, 28),
    ),
    "held": (run(1, V.HELD, 4),),
    "held long ago, then published": (run(1, V.HELD, 24 * 9), run(2, V.PUBLISHABLE, 52)),
    "the same, then refused": (
        run(1, V.HELD, 24 * 9),
        run(2, V.PUBLISHABLE, 52),
        run(3, V.BLOCKED, 4),
    ),
    "a second reading rejected": (
        run(1, V.QUARANTINED, 90, kind=K.BACKFILL),
        run(2, V.QUARANTINED, 4, kind=K.BACKFILL, rereads=1, whole=True),
    ),
    "a second reading held": (
        run(1, V.QUARANTINED, 90, kind=K.BACKFILL),
        run(2, V.HELD, 4, kind=K.BACKFILL, rereads=1, whole=True),
    ),
    "released": (run(1, V.PUBLISHABLE, 4, released=True, published=AT - 2 * HOUR),),
    "held, and closed": (run(1, V.HELD, 4, closed=AT - 2 * HOUR),),
    "rejected, and closed": (run(1, V.QUARANTINED, 4, closed=AT - 2 * HOUR),),
    "blocked, and closed long after": (
        run(1, V.BLOCKED, 90, kind=K.BACKFILL, closed=AT - 2 * HOUR),
        run(2, V.HELD, 4),
    ),
    "rejected, then one that started late": (
        run(1, V.QUARANTINED, 4),
        run(2, V.PUBLISHABLE, 2, kind=K.MANUAL, late=True),
    ),
    "corrections held": tuple(
        run(n, V.HELD, 6 - n, kind=K.BACKFILL, corrects=True) for n in (1, 2)
    ),
    "killed": (run(1, None, 4, status=RunStatus.FAILED),),
    "cancelled": (run(1, None, 4, status=RunStatus.CANCELLED),),
}
GOING = {
    "none": (),
    "daily": (GoingOn("daily", K.SCHEDULED, AT - HOUR),),
    "backfill": (GoingOn("daily", K.BACKFILL, AT - HOUR),),
}
INCIDENTS = {
    "none": (),
    **{state.value: (IncidentFact("k", "daily", state, 1, 1, AT - 5 * HOUR),) for state in S},
    "healed": (IncidentFact("k", "daily", S.HEALED, 1, 1, AT - 5 * HOUR, AT - HOUR),),
}
DOCUMENTS = {
    "none": (),
    "came long ago": (
        MissingDocument("daily", "a", AT - 300 * HOUR, Why.UNREADABLE, AT - 200 * HOUR),
    ),
    "came today": (MissingDocument("daily", "a", AT - 30 * HOUR, Why.UNREADABLE, AT - HOUR),),
    "gone for long": (MissingDocument("daily", "a", AT - 300 * HOUR, Why.UNREADABLE),),
    "gone since today": (MissingDocument("daily", "a", AT - 4 * HOUR, Why.UNREADABLE),),
    "one that we have": (MissingDocument("daily", "a", AT - 4 * HOUR, Why.UNREADABLE, held=True),),
    "a newer version": (MissingDocument("daily", "a", AT - 4 * HOUR, Why.UNREADABLE, newer=True),),
}
SAID = {
    "source blocked": {"the portal refuses access", "one-time collection refused by the portal"},
    "portal closed": {"the portal refuses access", "the portal is closed"},
    "run quarantined": {
        "daily run rejected",
        "run rejected",
        "read its files again and was not published either",
    },
    "run held for review": {
        "daily run held for review",
        "run held for review",
        "read its files again and was held for review",
        "correction of published documents held for review (2 times)",
    },
    "incident unhealed": {"The repair agent could not repair it.", RULES["incident unhealed"].what},
    "fix proposed": {"The repair agent proposes a fix.", RULES["fix proposed"].what},
    "incident partly healed": {
        "The repair agent has half a fix.",
        RULES["incident partly healed"].what,
    },
    "repair session lost": {"a repair was cut off"},
    "published without documents": {
        "1 document missing",
        "a newer version of 1 document is missing",
        "1 document may have changed",
        "published without some documents",
    },
}
"""The words that a line about the alert has. For `source stale` see `_tells`."""


def _tells(problem: Problem, rule: str, runs: tuple[RunFact, ...]) -> bool:
    if problem.resolved or problem.name != "Dutch laws":
        return False
    if rule == "source stale":
        # Its own line, or one that needs the owner about a daily run after the last good one.
        good = [r.published for r in runs if r.published and r.kind is not K.BACKFILL]
        since = {
            r.id
            for r in runs
            if r.kind is not K.BACKFILL and r.ended > max(good, default=r.ended - HOUR)
        }
        return problem.needs and (problem.what == RULES[rule].what or bool(problem.runs & since))
    if any(r.closed for r in runs) and problem.what == "alert about a run that you closed":
        return True
    return problem.what in SAID[rule] or any(words in problem.text for words in SAID[rule])


@pytest.mark.parametrize("closed", [(), (ClosedPortal(HOST, AT - 4 * HOUR),)])
@pytest.mark.parametrize("rule", [*SAID, "source stale"])
def test_an_alert_that_fires_is_never_hidden(rule: str, closed: tuple[ClosedPortal, ...]) -> None:
    label: dict[str, Any] = {"portal": HOST} if rule == "portal closed" else {"source": "daily"}
    mixes = product(RUNS.items(), GOING.items(), INCIDENTS.items(), DOCUMENTS.items())
    for (ran, runs), (goes, going_on), (repair, incidents), (lacks, missing) in mixes:
        found = problems(
            facts(
                *runs,
                going_on=going_on,
                incidents=incidents,
                missing=missing,
                closed=closed,
                alerts=(alert(rule, 3.9, **label),),
            )
        )
        told = [problem for problem in found if _tells(problem, rule, runs)]
        assert told, (rule, ran, goes, repair, lacks, [p.what for p in found])
        if closed:
            assert any(p.needs and HOST in p.command for p in found), (ran, goes, repair, lacks)


def _whats(found: Facts) -> list[tuple[str, bool, bool]]:
    return [(p.what, p.needs, p.resolved) for p in problems(found)]


@pytest.mark.parametrize("kind", [K.SCHEDULED, K.BACKFILL])
def test_a_closed_portal_needs_the_owner_whatever_runs(kind: RunKind) -> None:
    refused = run(1, V.BLOCKED, 4)
    going = (GoingOn("daily", kind, AT - HOUR),)
    found = facts(refused, going_on=going, closed=(ClosedPortal(HOST, AT - 4 * HOUR),))
    assert _whats(found) == [("the portal refuses access", True, False)]


@pytest.mark.parametrize("kind", [K.SCHEDULED, K.BACKFILL])
def test_no_run_that_goes_on_is_known_to_do_the_work_of_a_backfill(kind: RunKind) -> None:
    bad = run(1, V.QUARANTINED, 20, kind=K.BACKFILL, again="x")
    (problem,) = problems(facts(bad, going_on=(GoingOn("daily", kind, AT - HOUR),)))
    assert problem.needs and problem.command == backfill("x")
    assert "going on now has ended" in problem.text
    assert ("unless that one does" in problem.text) is (kind is K.BACKFILL)


def test_a_repair_that_was_cut_off_is_told_beside_its_incident() -> None:
    incident = IncidentFact("k", "daily", S.INVESTIGATING, 1, 1, AT - 5 * HOUR)
    lost = (alert("repair session lost", 2, source="daily"),)
    found = facts(run(1, V.QUARANTINED, 5), incidents=(incident,), alerts=lost)
    assert _whats(found) == [
        ("a repair was cut off", True, False),
        ("daily run rejected", False, False),
    ]


@pytest.mark.parametrize("how", ["rereads", "corrects"])
def test_reading_stored_files_does_not_show_that_the_portal_answers(how: str) -> None:
    more = {"rereads": 1} if how == "rereads" else {"corrects": True}
    stored = run(2, V.PUBLISHABLE, 2, kind=K.BACKFILL, **more)
    (problem,) = problems(facts(run(1, V.BLOCKED, 4), stored))
    assert problem.what == "the portal refuses access" and not problem.resolved


def test_two_sources_of_one_closed_portal_name_it_once() -> None:
    both = tuple(SourceInfo(key, key, (HOST,)) for key in ("daily", "eu"))
    closed = (ClosedPortal(HOST, AT - 4 * HOUR),)
    fired = (alert("portal closed", 4, portal=HOST.upper()),)
    found = facts(run(1, V.BLOCKED, 4, source="eu"), sources=both, closed=closed, alerts=fired)
    (problem,) = problems(found)
    assert problem.source == "eu" and problem.command.endswith(HOST)


def test_a_cancelled_daily_run_is_told_when_nothing_was_published_since() -> None:
    cancelled = run(2, None, 4, status=RunStatus.CANCELLED)
    alone = facts(run(1, V.PUBLISHABLE, 28), cancelled)
    assert _whats(alone) == [("daily run cancelled", False, False)]
    assert problems(facts(run(1, V.PUBLISHABLE, 5), cancelled)) == []
    assert problems(facts(cancelled, run(3, V.PUBLISHABLE, 1))) == []
    backfill = run(2, None, 4, status=RunStatus.CANCELLED, kind=K.BACKFILL)
    assert problems(facts(backfill)) == []


def test_thousands_of_failed_runs_take_no_time() -> None:
    """The time once grew with the cube of them: eleven seconds for these.

    Processor time, so that a busy machine does not fail it.
    """
    runs = [
        run(n, V.QUARANTINED if n % 4 == 0 else V.PUBLISHABLE, (4000 - n) * 4 + 1)
        for n in range(4000)
    ]
    began = time.process_time()
    assert all(problem.resolved for problem in problems(facts(*runs)))
    assert time.process_time() - began < 5


def test_work_that_is_not_done_is_never_hidden() -> None:
    """Every mix of three runs and an incident: a backfill or a held run that is not published has
    a line that is open, that needs the owner, and that has its own command."""
    made: dict[str, Any] = {
        "daily ok": lambda n, h: run(n, V.PUBLISHABLE, h),
        "daily rejected": lambda n, h: run(n, V.QUARANTINED, h),
        "daily refused": lambda n, h: run(n, V.BLOCKED, h),
        "daily held": lambda n, h: run(n, V.HELD, h),
        "backfill rejected": lambda n, h: run(n, V.QUARANTINED, h, kind=K.BACKFILL, again=f"x {n}"),
        "backfill refused": lambda n, h: run(n, V.BLOCKED, h, kind=K.BACKFILL, again=f"x {n}"),
        "backfill killed": lambda n, h: run(n, None, h, status=RunStatus.FAILED, kind=K.BACKFILL),
        "read again in part": lambda n, h: run(n, V.PUBLISHABLE, h, kind=K.BACKFILL, rereads=n - 1),
    }
    commands = {
        "daily held": lambda n: lawc("release", str(n)),
        "backfill rejected": lambda n: backfill(f"x {n}"),
        "backfill refused": lambda n: backfill(f"x {n}"),
        "backfill killed": lambda n: lawc("runs", "cancel", str(n)),
    }
    states = [None, *((state, None) for state in S if state is not S.HEALED), (S.HEALED, AT - HOUR)]
    for names, state, healer in product(product(made, repeat=3), states, (True, False)):
        runs = [
            made[name](n, h) for n, (name, h) in enumerate(zip(names, (28, 16, 4), strict=True), 1)
        ]
        incidents: tuple[IncidentFact, ...] = ()
        if state is not None:
            incidents = (IncidentFact("k", "daily", state[0], 1, 3, AT - 27 * HOUR, state[1]),)
        found = problems(facts(*runs, incidents=incidents, healer_enabled=healer))
        for n, name in enumerate(names, 1):
            if name in commands:
                want = commands[name](n)
                told = [p for p in found if n in p.runs and want in p.command.splitlines()]
                assert told and all(p.needs and not p.resolved for p in told), (names, state)
        for problem in found:
            assert problem.resolved or "later run was published" not in problem.text, (names, state)
            assert (
                problem.resolved
                or state is None
                or healer
                or problem.needs
                or (problem.what.startswith("the portal refuses"))
            ), (names, state, problem)


def _reread(number: int, verdict: RunVerdict, *, whole: bool, closed: bool) -> RunFact:
    shut = AT - HOUR if closed else None
    more: dict[str, Any] = {"kind": K.BACKFILL, "rereads": 1, "whole": whole, "closed": shut}
    return run(number, verdict, 6 - number, **more)


def test_no_second_reading_that_is_open_is_hidden() -> None:
    """Over every mix of a backfill, two readings of its files, and what a person closed."""
    states = [V.HELD, V.QUARANTINED, V.BLOCKED]
    yes = [True, False]
    readings = list(product(states, yes, yes))
    count = 0
    for origin, shut, one, two in product(states, (None, 2, 50), readings, [None, *readings]):
        closed = None if shut is None else AT - shut * HOUR
        runs = [run(1, origin, 90, kind=K.BACKFILL, again="x", closed=closed)]
        runs.append(_reread(2, one[0], whole=one[1], closed=one[2]))
        if two is not None:
            runs.append(_reread(3, two[0], whole=two[1], closed=two[2]))
        found = [problem for problem in problems(facts(*runs)) if not problem.resolved]
        for reading in runs:
            if reading.closed is None:
                count += 1
                typed = [line for p in found for line in (p.command + "\n" + p.other).splitlines()]
                assert close(reading.id) in typed, (runs, found)
    assert count > 500

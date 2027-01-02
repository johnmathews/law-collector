"""What the email says of a source that only keeps daily copies (docs/collectors.md §6.6)."""

import shlex
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import text as text_of
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc import cli
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Run, RunKind, RunStatus, RunVerdict, Source
from lawc.digest.collect import collect
from lawc.digest.commands import COMPOSE, close, copy, lawc
from lawc.digest.facts import (
    Alerts,
    ClosedPortal,
    CopyFact,
    Facts,
    GoingOn,
    MissedRun,
    RunFact,
    SourceInfo,
)
from lawc.digest.problems import Problem, problems
from lawc.digest.render import html, text
from lawc.digest.view import State, build
from lawc.runs.copies import GAVE_WAY, LATE_START, NOT_ENDED, OTHER_ROUTE
from lawc.runs.locking import source_lock

if TYPE_CHECKING:
    from tests.digest.digest_helpers import AT, HOST, HOUR, SINCE, alert, facts, run
else:  # pytest puts this folder on the path, not the repository
    from digest_helpers import AT, HOST, HOUR, SINCE, alert, facts, run

V, K, S = RunVerdict, RunKind, RunStatus
Sessions = async_sessionmaker[AsyncSession]
SOURCES = (SourceInfo("daily", "UK handbook", (HOST,), copies=True),)
LOST = "What the portal changes before the next complete copy is lost."
GOES_ON = "This goes on from it, and asks only for what is missing:"
NOW = lawc("run", "daily", "--defer")


def copied(number: int, ago: float, *why: str, **more: Any) -> RunFact:
    """A run that kept copies and ended `ago` hours before the email: complete without a `why`."""
    complete = not why and more.get("status", S.SUCCEEDED) is S.SUCCEEDED
    made = CopyFact(complete, (AT - ago * HOUR).date(), why)
    return run(number, None, ago, copy=made, **more)


def copies(*runs: RunFact, **more: Any) -> Facts:
    return facts(*runs, **{"sources": SOURCES} | more)


def only(found: Facts) -> Problem:
    (problem,) = problems(found)
    return problem


def board(found: Facts) -> tuple[State, str]:
    return next((li.state, li.text) for li in build(found).board if li.name == "UK handbook")


# --- a complete copy --------------------------------------------------------------- #


def test_complete_copies_are_no_problem_and_the_board_says_that_nothing_is_published() -> None:
    found = copies(*(copied(n, 124 - 24 * n) for n in range(1, 6)))
    assert problems(found) == []
    assert build(found).title == "Nothing needs you"
    assert board(found) == (State.OK, "Copied, not published (07:00)")


def test_a_complete_copy_by_hand_of_a_source_that_is_switched_off_is_no_problem() -> None:
    off = (replace(SOURCES[0], enabled=False),)
    by_hand = copied(1, 4, kind=K.MANUAL)
    assert problems(copies(by_hand, sources=off, scheduled=frozenset())) == []


@pytest.mark.parametrize(
    ("found", "state", "said"),
    [
        (copies(), State.NONE, "No complete copy yet"),
        (copies(copied(1, 50)), State.NONE, "Last copied Sun 27 Dec 09:00, not published"),
        (
            copies(copied(1, 4), going_on=(GoingOn("daily", K.MANUAL, AT - HOUR / 2),)),
            State.OK,
            "Copied, not published (07:00), next run still going since 10:30",
        ),
        (
            copies(going_on=(GoingOn("daily", K.SCHEDULED, AT - HOUR / 2),)),
            State.NONE,
            "Still going since 10:30",
        ),
        (
            # A reading publishes, but says nothing about today's copy.
            copies(run(1, V.PUBLISHABLE, 2, kind=K.BACKFILL, reads_copy=True)),
            State.NONE,
            "No complete copy yet",
        ),
        (
            copies(copied(1, 28), copied(2, 4, "1 request got no answer")),
            State.ACT,
            "No complete copy since 07:00",
        ),
        (
            # Red, also on a day with a complete copy.
            copies(copied(1, 4), alerts=(alert("portal key ends soon", 1, source="daily"),)),
            State.ACT,
            "Our key for the portal ends soon since 10:00",
        ),
    ],
)
def test_the_board_says_what_became_of_the_copy(found: Facts, state: State, said: str) -> None:
    assert board(found) == (state, said)


# --- a copy that is not complete ---------------------------------------------------- #


@pytest.mark.parametrize(
    ("newest", "says"),
    [
        (
            copied(2, 4, "2 requests got no answer"),
            "Today's copy is not complete: 2 requests got no answer.",
        ),
        (
            copied(
                2, 4, "1 request got no answer", "3 documents failed (fetch 1, hash_mismatch 2)"
            ),
            "Today's copy is not complete: 1 request got no answer and 3 documents could not be "
            "collected.",
        ),
        (
            copied(2, 4, NOT_ENDED, "1 request got no answer", status=S.FAILED),
            "Today's copy stopped on an error before it was done.",
        ),
        (
            copied(2, 4, NOT_ENDED, status=S.FAILED, unreachable=True),
            "Today's copy stopped: the portal gave an error or did not answer.",
        ),
        (
            copied(
                2,
                4,
                NOT_ENDED,
                "5 requests got no answer",
                status=S.FAILED,
                silent_host="portal.example",
                silent_requests=5,
            ),
            "Today's copy stopped: the portal (portal.example) gave an error or no answer to 5 "
            "requests in a row.",
        ),
        (
            copied(2, 4, status=S.FAILED),
            "Today's copy was cut off before it was done, for example by a restart.",
        ),
        (
            copied(2, 4, NOT_ENDED, status=S.CANCELLED),
            "Today's copy was cancelled before it was done.",
        ),
    ],
    ids=["incomplete", "two reasons", "failed", "no answer", "silent", "cut off", "cancelled"],
)
def test_a_copy_that_is_not_complete_says_why_and_how_to_go_on(newest: RunFact, says: str) -> None:
    problem = only(copies(copied(1, 28), newest))
    assert (problem.name, problem.what) == ("UK handbook", "no complete copy today")
    assert problem.needs and not problem.resolved
    assert problem.text == f"{says} {LOST} {GOES_ON}"
    assert problem.command == NOW and not problem.other


def test_no_word_says_that_something_was_to_be_published() -> None:
    for status in (S.SUCCEEDED, S.FAILED, S.CANCELLED):
        problem = only(copies(copied(1, 28), copied(2, 4, NOT_ENDED, status=status)))
        assert "publish" not in f"{problem.what} {problem.text}"


def test_several_in_a_row_are_one_line_that_a_later_copy_closes() -> None:
    bad = [copied(n, 76 - 24 * n, f"{n} requests got no answer") for n in (2, 3)]
    problem = only(copies(copied(1, 52), *bad))
    assert (problem.began, problem.runs) == (AT - 28 * HOUR, frozenset({2, 3}))
    assert problem.text.startswith("Today's copy is not complete: 3 requests")
    closed = only(copies(copied(1, 52), *bad, copied(4, 2)))
    assert closed.resolved and not closed.needs and not closed.command
    assert (closed.what, closed.ended) == ("daily copy not complete (2 times)", AT - 2 * HOUR)
    assert closed.text == (
        "It was not complete: 3 requests got no answer. A later copy is complete."
    )
    # Told once, in the email of the day on which it ended.
    assert problems(copies(copied(1, 99), copied(2, 75, "x"), copied(3, 51))) == []


def test_a_run_that_fails_on_a_day_with_a_copy_loses_nothing() -> None:
    assert problems(copies(copied(1, 4), copied(2, 2, "1 request got no answer"))) == []


def test_the_first_daily_run_that_publishes_closes_the_line_too() -> None:
    """After the switch to publishing no copy comes any more."""
    problem = only(copies(copied(1, 28, "1 request got no answer"), run(2, V.PUBLISHABLE, 4)))
    assert (problem.ended, problem.text) == (
        AT - 4 * HOUR,
        "It was not complete: 1 request got no answer. A later run was published.",
    )


def test_a_copy_of_an_earlier_day_is_not_gone_on_from() -> None:
    problem = only(copies(copied(1, 52), copied(2, 28, "1 request got no answer")))
    assert problem.what == "no complete copy"
    assert problem.text == (
        "The copy of Mon 28 Dec is not complete: 1 request got no answer. "
        f"{LOST} This starts today's copy:"
    )
    assert problem.command == NOW


@pytest.mark.parametrize(
    ("why", "says"),
    [
        (OTHER_ROUTE, "it took a route that does not list everything"),
        (LATE_START, "it was started from a later time than was due"),
    ],
)
def test_a_run_that_never_could_be_complete_is_not_gone_on_from(why: str, says: str) -> None:
    problem = only(copies(copied(1, 28), copied(2, 4, why, kind=K.MANUAL)))
    assert problem.text == (
        f"Today's copy is not complete: {says}. {LOST} This starts today's copy:"
    )


def test_the_email_says_what_a_collector_found_missing() -> None:
    """Each request had its answer, so the run succeeded (`BaseCollector.gaps`)."""
    gaps = ("the glossary is not there", "the list names 1 chapters, and at least 9 are expected")
    problem = only(copies(copied(1, 28), copied(2, 4, *gaps)))
    assert problem.text.startswith(f"Today's copy is not complete: {gaps[0]} and {gaps[1]}. ")


def test_a_first_copy_has_a_container_of_its_own_and_goes_on_on_any_day() -> None:
    """It can take days, and the worker makes one run at a time."""
    found = copies(copied(1, 4, status=S.FAILED))
    assert only(found).command == copy("daily")
    assert only(found).command == f"{COMPOSE} run --detach worker run daily"
    earlier = only(copies(copied(1, 28, "1 request got no answer")))
    assert earlier.command == copy("daily", goes_on_from=1)
    assert earlier.text.endswith(GOES_ON)
    parser = cli._parser()
    for command in (only(found).command, earlier.command):
        words = shlex.split(command)
        args = parser.parse_args(words[words.index("worker") + 1 :])
        assert (args.command, args.source) == ("run", "daily")
    assert args.reuse_run == 1
    runbook = (Path(__file__).resolve().parents[2] / "docs" / "operations.md").read_text("utf-8")
    shape = copy("SOURCE").replace("SOURCE", "<source>")
    assert shape in runbook.replace(" --name lawc-first-copy", "")


def test_a_copy_by_hand_of_a_source_that_is_switched_off() -> None:
    off = {"sources": (replace(SOURCES[0], enabled=False),), "scheduled": frozenset[str]()}
    problem = only(copies(copied(1, 4, "1 request got no answer", kind=K.MANUAL), **off))
    assert problem.what == "no complete copy today" and not problem.needs
    assert problem.command == copy("daily")
    assert problems(copies(copied(1, 28, "1 request got no answer", kind=K.MANUAL), **off)) == []


def turn(number: int, ago: float) -> RunFact:
    """A run that gave way to the others."""
    made = copied(number, ago, GAVE_WAY, status=S.CANCELLED)
    assert made.copy is not None
    return replace(made, copy=replace(made.copy, gave_way=True))


def test_a_copy_that_took_turns_and_was_completed_that_day_is_not_told() -> None:
    found = copies(copied(1, 28), turn(2, 4), turn(3, 2), copied(4, 1))
    assert problems(found) == []
    assert board(found)[0] is State.OK


def test_a_completed_copy_is_shown_as_copied_also_while_another_run_waits() -> None:
    found = copies(copied(1, 28), turn(2, 6), copied(3, 4), queued=frozenset({"daily"}))
    assert problems(found) == []
    assert board(found) == (State.OK, "Copied, not published (07:00)")


def test_a_copy_that_still_takes_turns_is_not_told() -> None:
    found = copies(copied(1, 28), turn(2, 4), turn(3, 2), queued=frozenset({"daily"}))
    assert problems(found) == []
    assert board(found) == (State.NONE, "Not done yet, goes on after other runs")


def test_after_a_deploy_cut_a_turn_short_nothing_needs_a_person() -> None:
    cut = copied(3, 2, NOT_ENDED, status=S.CANCELLED)
    found = copies(copied(1, 28), turn(2, 4), cut, queued=frozenset({"daily"}))
    line = only(found)
    assert not line.needs and line.runs == {3}
    assert line.text.endswith("Another run is going on now.")
    assert only(replace(found, queued=frozenset())).needs


def test_a_copy_that_gave_way_and_has_no_next_turn_needs_a_person() -> None:
    line = only(copies(copied(1, 28), turn(2, 4), turn(3, 2)))
    assert line.needs and line.runs == {3}
    assert "is not done. It gave way to other runs, and nothing goes on from it." in line.text
    assert GOES_ON in line.text and line.command == NOW


def test_only_the_runs_that_failed_between_the_turns_are_told() -> None:
    failed = copied(3, 3, "1 request got no answer")
    line = only(copies(copied(1, 28), turn(2, 4), failed, turn(4, 2), copied(5, 1)))
    assert line.resolved and line.runs == {3}
    assert line.what == "daily copy not complete"


def test_a_copy_that_was_not_done_by_midnight_is_one_line() -> None:
    late = (copied(1, 52), turn(2, 28), turn(3, 26), turn(4, 24))
    line = only(copies(*late))
    assert line.needs and line.runs == {4}
    assert "was not done by midnight. It takes turns with the other runs" in line.text
    assert LOST in line.text
    # Today's copy goes on by itself, so there is nothing to do.
    line = only(copies(*late, turn(5, 2), queued=frozenset({"daily"})))
    assert not line.needs and not line.resolved and line.runs == {4}
    assert line.text.endswith("Another run is going on now.")
    line = only(copies(*late, turn(5, 2), copied(6, 1)))
    assert line.resolved and line.text.endswith("A later copy is complete.")


def test_while_another_run_goes_on_there_is_nothing_to_do() -> None:
    going = (GoingOn("daily", K.SCHEDULED, AT - HOUR / 2),)
    found = copies(copied(1, 28), copied(2, 4, "1 request got no answer"), going_on=going)
    problem = only(found)
    assert not problem.needs and not problem.command
    assert problem.text.endswith("got no answer. Another run is going on now.")
    assert board(found) == (State.NONE, "Still going since 10:30")


def test_a_closed_portal_comes_first() -> None:
    found = copies(
        copied(1, 28),
        copied(2, 4, "1 request got no answer"),
        closed=(ClosedPortal(HOST, AT - 4 * HOUR),),
        alerts=(
            alert("portal closed", 4, portal=HOST),
            alert("daily copy missed", 1, source="daily"),
        ),
    )
    problem = only(found)
    assert problem.needs and problem.command.splitlines() == [lawc("rates", "show", HOST), NOW]
    assert problem.text == (
        "Today's copy is not complete: 1 request got no answer. We stopped asking this portal for "
        "documents after it refused. The first command shows why, and how to start again. Then the "
        "second makes the copy:"
    )


def test_a_copy_that_a_person_closed() -> None:
    bad = copied(2, 28, "1 request got no answer", closed=AT - HOUR, closed_why="a trial")
    problem = only(copies(copied(1, 52), bad))
    assert problem.resolved and problem.closed
    assert problem.text == "It was not complete: 1 request got no answer. Your reason: a trial"


def test_a_daily_run_that_did_not_start() -> None:
    late = (alert("daily copy missed", 1, source="daily"),)
    problem = only(copies(missed=(MissedRun("daily", AT - 30 * HOUR, None),), alerts=late))
    assert (problem.what, problem.command) == ("daily run did not start", NOW)
    problem = only(copies(missed=(MissedRun("daily", AT - 30 * HOUR, AT - HOUR),)))
    assert problem.text == "A later copy is complete."


# --- the alerts ----------------------------------------------------------------------- #


def test_the_alert_about_a_missed_copy_adds_nothing_to_the_line_of_the_copy() -> None:
    late = (alert("daily copy missed", 1, source="daily"),)
    bad = copied(1, 52), copied(2, 4, "1 request got no answer")
    assert only(copies(*bad, alerts=late)).runs == {2}
    # Without such a line, or behind one that is resolved, it has its own.
    alone = only(copies(alerts=late))
    assert (alone.what, alone.needs) == ("no complete copy for more than a day", True)
    assert alone.text == "What the portal changed meanwhile is lost. To make today's copy now:"
    assert alone.command == NOW
    assert len(problems(copies(*bad, copied(3, 2), alerts=late))) == 2


def test_the_alert_about_a_key_says_where_a_new_one_goes() -> None:
    ends = (alert("portal key ends soon", 4, portal=HOST, setting="LAWC_X", ends="14 Jan"),)
    problem = only(copies(alerts=ends))
    assert (problem.name, problem.what) == ("UK handbook", "our key for the portal ends soon")
    assert problem.needs and problem.text == (
        "Without a new one the portal refuses us. Ask the portal for it, and put it in the "
        "worker's settings. How:"
    )
    assert problem.command.endswith("docs/operations.md#23-a-portals-key")


# --- reading the copies ------------------------------------------------------------------ #


def test_a_held_reading_keeps_its_words_and_another_is_read_again() -> None:
    reading = {"kind": K.BACKFILL, "reads_copy": True}
    held = only(copies(run(1, V.HELD, 4, **reading)))
    assert held.what == "one-time collection held for review"
    assert held.command == lawc("release", "1")
    for verdict, status in ((V.QUARANTINED, S.SUCCEEDED), (None, S.FAILED)):
        problem = only(copies(run(1, verdict, 4, status=status, **reading)))
        assert problem.command == lawc("read-copies", "daily")
        assert problem.text.endswith(
            "It read a daily copy, and nothing reads that again by itself. To read it once more:"
        )
    assert close(1) in only(copies(run(1, V.QUARANTINED, 4, **reading))).other
    part = only(copies(run(1, V.QUARANTINED, 4, **reading, reads_part=True)))
    assert part.command == lawc("read-copies", "daily", "--works", "ID")
    assert "in the row of run 1, in stats.read_copies.works" in part.text


# --- from the tables ---------------------------------------------------------------------- #


@pytest.fixture
def source(source: RegisteredSource) -> RegisteredSource:
    return replace(source, config=source.config.model_copy(update={"collect_only": True}))


@pytest.fixture
async def source_id(sessions: Sessions) -> int:
    async with sessions.begin() as session:
        row = Source(key="daily", name="daily", jurisdiction="uk")
        session.add(row)
        await session.flush()
        return row.id


async def _run(sessions: Sessions, source_id: int, ago: float, **values: Any) -> int:
    """A complete copy that started `ago` hours before the email and took six minutes."""
    started = AT - ago * HOUR
    why = values.pop("why", [])
    stats = {"route": "feed", "copies": {"complete": not why, "why": why}}
    row = {
        "source_id": source_id,
        "kind": K.SCHEDULED,
        "status": S.SUCCEEDED,
        "started_at": started,
        "finished_at": started + HOUR / 10,
        "stats": stats,
    }
    async with sessions.begin() as session:
        made = Run(**row | values)
        session.add(made)
        await session.flush()
        return made.id


async def _read(sessions: Sessions, source: RegisteredSource, *, now: datetime = AT) -> Facts:
    return await collect(sessions, [source], Alerts(), SINCE, AT, clock=lambda: now)


async def test_five_good_copies_give_no_line(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    for day in range(5):
        await _run(sessions, source_id, 4.5 + 24 * (4 - day))
    found = await _read(sessions, source)
    assert found.going_on == () and found.sources[0].copies
    assert [fact.copy and fact.copy.complete for fact in found.runs] == [True] * 5
    assert problems(found) == []
    (line, _) = build(found).board
    assert (line.state, line.text) == (State.OK, "Copied, not published (06:36)")


async def test_a_copy_that_runs_and_one_whose_process_died(
    sessions: Sessions, source: RegisteredSource, source_id: int, fresh_database_url: str
) -> None:
    await _run(sessions, source_id, 28.5)
    began = {"copies": {"goes_on_from": [], "began": AT.isoformat()}}
    await _run(sessions, source_id, 4.5, status=S.RUNNING, finished_at=None, stats=began)
    async with source_lock(sessions.kw["bind"], source_id, "daily"):
        found = await _read(sessions, source)
    assert [going.started for going in found.going_on] == [AT - 4.5 * HOUR]
    assert problems(found) == []
    (problem,) = problems(await _read(sessions, source))
    assert "was cut off before it was done" in problem.text and problem.needs


async def test_an_incomplete_copy_and_the_day_it_is_of(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    await _run(sessions, source_id, 28.5)
    await _run(sessions, source_id, 4.5, why=["1 request got no answer"])
    (_, newest) = (await _read(sessions, source)).runs
    assert newest.copy == CopyFact(False, AT.date(), ("1 request got no answer",))
    # The day is that of the source, not of Amsterdam: here it is still the day before.
    west = source.config.schedule.model_copy(update={"timezone": "America/Los_Angeles"})
    there = replace(source, config=source.config.model_copy(update={"schedule": west}))
    (_, newest) = (await _read(sessions, there)).runs
    assert newest.copy is not None and newest.copy.day == AT.date() - timedelta(days=1)


async def test_a_run_that_gave_way_is_known_from_its_row(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    await _run(sessions, source_id, 28.5)
    await _run(sessions, source_id, 4.5, status=S.CANCELLED, why=[GAVE_WAY])
    found = await _read(sessions, source)
    assert [fact.copy and fact.copy.gave_way for fact in found.runs] == [False, True]
    assert found.queued == frozenset()
    async with sessions.begin() as session:
        await session.execute(
            text_of(
                "INSERT INTO procrastinate_jobs (queue_name, task_name, lock, status) VALUES "
                "('runs', 'x', 'lawc.run:daily', 'todo'), ('runs', 'x', 'lawc.run:eu', 'succeeded')"
            )
        )
    found = await _read(sessions, source)
    assert found.queued == {"daily"}
    assert problems(found) == []
    # Of an email for a day long ago nobody knows what waited then.
    later = await _read(sessions, source, now=AT + 99 * HOUR)
    assert later.queued == {"daily"}


async def test_a_run_that_never_came_ends_with_the_next_complete_copy(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    await _run(sessions, source_id, 52.5)
    (missed,) = (await _read(sessions, source)).missed
    assert (missed.times, missed.ended) == (2, None)
    last = await _run(sessions, source_id, 2)
    found = await _read(sessions, source)
    assert last and [missed.ended for missed in found.missed] == [AT - 1.9 * HOUR]


async def test_a_part_of_a_copy_is_done_by_that_part_or_by_the_whole(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    async def read(ago: int, *works: str) -> int:
        reading = {"run": 7, "day": "2026-12-28"} | ({"works": list(works)} if works else {})
        stats = {"read_copies": reading}
        return await _run(
            sessions, source_id, ago, verdict=V.QUARANTINED, kind=K.BACKFILL, stats=stats
        )

    whole, part = await read(9), await read(8, "A", "B")
    less, more = await read(7, "A"), await read(6, "A", "B", "C")
    again = await read(5)
    found = {fact.id: fact for fact in (await _read(sessions, source)).runs}
    assert found[whole].redone_by == (again,) and found[part].redone_by == (more, again)
    assert found[less].redone_by == (more, again)
    assert [found[n].reads_part for n in (whole, part, again)] == [False, True, False]


async def test_a_reading_is_done_when_the_same_copy_is_published_later(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    def reading(of: int, **more: Any) -> dict[str, Any]:
        stats = {"read_copies": {"run": of, "day": "2026-12-28"}, **more}
        return {"kind": K.BACKFILL, "stats": stats}

    window = {"route": "feed", "window": ["2026-12-28", "2026-12-28"]}
    killed = await _run(sessions, source_id, 9, status=S.FAILED, **reading(7))
    bad = await _run(sessions, source_id, 8, verdict=V.QUARANTINED, **reading(7, **window))
    other = await _run(sessions, source_id, 7, verdict=V.PUBLISHABLE, **reading(8, **window))
    found = {fact.id: fact for fact in (await _read(sessions, source)).runs}
    assert found[killed].reads_copy and found[bad].again == ""
    assert found[killed].redone_by == (bad,) and found[bad].redone_by == ()
    good = await _run(sessions, source_id, 6, verdict=V.PUBLISHABLE, **reading(7, **window))
    found = {fact.id: fact for fact in (await _read(sessions, source)).runs}
    assert found[bad].redone_by == (good,) and other
    assert [p for p in problems(await _read(sessions, source)) if not p.resolved] == []


# --- which documents failed ---------------------------------------------------------- #


def failing(*documents: str, **more: Any) -> RunFact:
    why = f"{len(documents)} documents failed (fetch {len(documents)})"
    made = copied(2, 4, why, source="uk_govuk", **more)
    assert made.copy is not None
    return replace(made, copy=replace(made.copy, failed=documents))


PORTAL = (SourceInfo("uk_govuk", "GOV.UK", (HOST,), copies=True),)
FILE = "https://files.example/media/5a7f0c/towing.pdf"


def test_the_first_documents_that_fail_are_named_with_a_link() -> None:
    """One that fails every day keeps each copy from being complete, until it is left out."""
    found = copies(failing("/guidance/vat", FILE, "/a", "/b"), sources=PORTAL)
    problem = only(found)
    assert "4 documents could not be collected" in problem.text
    assert [(each.named.name, each.named.url, each.text) for each in problem.about] == [
        ("guidance/vat", "https://www.gov.uk/guidance/vat", "could not be collected."),
        ("towing.pdf", FILE, "could not be collected."),
        ("a", "https://www.gov.uk/a", "could not be collected."),
    ]
    assert FILE in html(build(found)) and "towing.pdf" in text(build(found))


def test_a_document_that_failed_has_the_name_of_its_list() -> None:
    made = failing("prin2a")
    assert made.copy is not None
    called = replace(made.copy, called={"prin2a": "PRIN 2A The Consumer Duty"})
    sources = (SourceInfo("uk_fca_handbook", "FCA Handbook", (HOST,), copies=True),)
    found = copies(replace(made, source="uk_fca_handbook", copy=called), sources=sources)
    [about] = only(found).about
    assert about.named.name == "PRIN 2A The Consumer Duty"
    assert about.named.url == "https://handbook.fca.org.uk/handbook/prin2a"


def test_of_a_run_that_stopped_no_document_is_named() -> None:
    """The portal was down: every document after that failed."""
    made = failing("/guidance/vat", status=S.FAILED, unreachable=True)
    assert only(copies(made, sources=PORTAL)).about == ()


async def test_the_failed_documents_come_from_the_row_of_the_run(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    failed = [{"native_id": name, "url": "x"} for name in ("one", "two", "one")]
    failed[1]["name"] = "The second act"
    made = {"complete": False, "why": ["3 documents failed (fetch 3)"]}
    good = V.PUBLISHABLE
    await _run(sessions, source_id, 4, stats={"copies": made, "failed_documents": failed})
    await _run(sessions, source_id, 3, stats={"failed_documents": failed}, verdict=good)
    found = [run.copy for run in (await _read(sessions, source)).runs]
    assert [copy and copy.failed for copy in found] == [("one", "two"), None]
    assert found[0] is not None and found[0].called == {"two": "The second act"}

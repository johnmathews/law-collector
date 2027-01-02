"""What the email reads from the tables, as of one moment."""

import io
import shlex
import zipfile
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from xml.etree.ElementTree import Element

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc import cli
from lawc.collectors.base import CollectsNamedWorks, ParseError
from lawc.collectors.eu_cellar import _xml, formex, xhtml
from lawc.collectors.nl_op import stop
from lawc.collectors.registry import RegisteredSource, Registry
from lawc.db.models import (
    ChangeEvent,
    ChangeKind,
    Expression,
    RawSnapshot,
    Run,
    RunKind,
    RunStatus,
    RunVerdict,
    Source,
    Tombstone,
    TombstoneReason,
    Work,
)
from lawc.db.models.fetch import FetchHost
from lawc.db.models.first_batch import FirstBatchRelease
from lawc.db.models.healer import Incident, IncidentState
from lawc.db.models.missing import MissingReason, MissingVersion
from lawc.digest.collect import (
    NAMES,
    _again,
    _Routes,
    _why,
    _work,
    collect,
    missed_runs,
    redoes,
    source_infos,
)
from lawc.digest.commands import lawc
from lawc.digest.facts import SOME, Alerts, Facts, Why
from lawc.digest.problems import PLANNED, problems
from lawc.digest.view import build
from lawc.fetch.fetcher import _spool_errors
from lawc.pipeline.publish import release_run
from lawc.pipeline.verdicts import CORRECTS
from lawc.runs.close import CLOSED
from lawc.runs.locking import source_lock
from lawc.runs.reparse import REPARSE_OF
from lawc.runs.service import STARTS_LATE, check_arguments

if TYPE_CHECKING:
    from tests.digest.digest_helpers import AT, HOST, SINCE
else:  # pytest puts this folder on the path, not the repository
    from digest_helpers import AT, HOST, SINCE

Sessions = async_sessionmaker[AsyncSession]
HOUR = timedelta(hours=1)
HELD = "3 of 37 fetched documents (8%, limit 5%) are unverified: the rest"


@pytest.fixture
async def source_id(sessions: Sessions) -> int:
    async with sessions.begin() as session:
        row = Source(key="daily", name="daily", jurisdiction="nl")
        session.add(row)
        await session.flush()
        return row.id


async def _run(sessions: Sessions, source_id: int, ago: float, **values: Any) -> int:
    """A published daily run that started `ago` hours before the email and took six minutes."""
    started = AT - ago * HOUR
    async with sessions.begin() as session:
        run = Run(
            **{
                "source_id": source_id,
                "kind": RunKind.SCHEDULED,
                "status": RunStatus.SUCCEEDED,
                "verdict": RunVerdict.PUBLISHABLE,
                "started_at": started,
                "finished_at": started + HOUR / 10,
                "stats": {},
            }
            | values
        )
        session.add(run)
        await session.flush()
        return run.id


async def _read(sessions: Sessions, source: RegisteredSource, *, now: datetime = AT) -> Facts:
    return await collect(sessions, [source], Alerts(), SINCE, AT, clock=lambda: now)


async def _event(sessions: Sessions, source_id: int, run_id: int, when: datetime) -> None:
    async with sessions.begin() as session:
        count = await session.scalar(select(func.count()).select_from(Work))
        work = Work(source_id=source_id, jurisdiction="nl", native_id=f"w{count}", type="wet")
        session.add(work)
        await session.flush()
        session.add(
            ChangeEvent(kind=ChangeKind.ADDED, work_id=work.id, run_id=run_id, recorded_at=when)
        )


async def test_a_released_run_was_held_until_its_release(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    reason = f"released by hand: fine; it was held: {HELD}"
    early = await _run(sessions, source_id, 4.5, verdict_reason=reason)
    late = await _run(sessions, source_id, 3.5, verdict_reason=reason)
    await _event(sessions, source_id, early, AT - HOUR)
    await _event(sessions, source_id, late, AT + HOUR)
    found = {run.id: run for run in (await _read(sessions, source)).runs}
    assert (found[early].published, found[early].released) == (AT - HOUR, True)
    assert found[early].reason == HELD
    assert (found[late].verdict, found[late].published) == (RunVerdict.HELD, None)


async def test_the_sources_whose_first_batch_is_released(
    sessions: Sessions, source_id: int, source: RegisteredSource
) -> None:
    """As it was then: one that was released after the moment of the email does not count."""
    batch = await _run(sessions, source_id, 30)
    assert (await _read(sessions, source)).batch_released == frozenset()
    async with sessions.begin() as session:
        release = FirstBatchRelease(
            source_id=source_id, run_id=batch, works=200, released_by="Ann", why="it is right"
        )
        release.released_at = AT + HOUR
        session.add(release)
    assert (await _read(sessions, source)).batch_released == frozenset()
    async with sessions.begin() as session:
        (await session.get_one(FirstBatchRelease, source_id)).released_at = AT - HOUR
    assert (await _read(sessions, source)).batch_released == {"daily"}


async def test_a_release_that_changed_nothing_counts_from_the_end_of_the_run(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    await _run(sessions, source_id, 4.5, verdict_reason=f"released by hand; it was held: {HELD}")
    (run,) = (await _read(sessions, source)).runs
    assert run.released and run.published == run.ended


async def test_a_held_run_that_a_later_one_overtook(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    def stats(days: int) -> dict[str, Any]:
        return {"route": "feed", "since": (AT - timedelta(days=days)).isoformat()}

    held = {"verdict": RunVerdict.HELD, "verdict_reason": HELD}
    first = await _run(sessions, source_id, 52, stats=stats(5), **held)
    second = await _run(sessions, source_id, 28, stats=stats(4), **held)
    later = await _run(sessions, source_id, 4, stats=stats(4))
    found = {run.id: run.overtaken_by for run in (await _read(sessions, source)).runs}
    assert found == {first: None, second: later, later: None}


async def test_a_run_that_goes_on_and_one_whose_process_died(
    sessions: Sessions, source: RegisteredSource, source_id: int, fresh_database_url: str
) -> None:
    running = {"status": RunStatus.RUNNING, "verdict": None, "finished_at": None}
    await _run(sessions, source_id, 1, **running)
    engine = sessions.kw["bind"]
    async with source_lock(engine, source_id, "daily"):
        facts = await _read(sessions, source)
    assert [run.started for run in facts.going_on] == [AT - HOUR] and facts.runs == ()
    facts = await _read(sessions, source)
    assert facts.going_on == ()
    assert [(run.status, run.ended) for run in facts.runs] == [(RunStatus.FAILED, AT - HOUR)]


async def test_a_run_that_is_being_published_goes_on(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    await _run(sessions, source_id, 5, verdict=None)  # a large one takes hours to publish
    await _run(sessions, source_id, 30, verdict=None)  # the dashboard's limit is a day
    facts = await _read(sessions, source)
    assert (len(facts.going_on), len(facts.runs)) == (1, 1)


async def test_what_came_after_the_moment_is_left_out(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    await _run(sessions, source_id, -1)
    ending = await _run(sessions, source_id, 1, finished_at=AT + HOUR)
    assert ending
    facts = await _read(sessions, source, now=AT + 2 * HOUR)
    assert facts.runs == () and len(facts.going_on) == 1


async def test_the_marks_of_a_run(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    first = await _run(sessions, source_id, 5, verdict=RunVerdict.QUARANTINED)
    await _run(sessions, source_id, 4, stats={REPARSE_OF: first, CORRECTS: {"x": 1}})
    await _run(
        sessions,
        source_id,
        3,
        status=RunStatus.FAILED,
        verdict=RunVerdict.QUARANTINED,
        verdict_reason="the run failed before discovery finished (CollectorError: the SPARQL "
        "request failed: error)",
    )
    runs = (await _read(sessions, source)).runs
    assert [run.rereads for run in runs] == [None, first, None]
    assert [run.whole for run in runs] == [False, False, False]
    assert [run.corrects for run in runs] == [False, True, False]
    assert [run.unreachable for run in runs] == [False, False, True]
    assert [(run.silent_host, run.silent_requests) for run in runs] == [("", 0)] * 3


async def test_the_portal_that_gave_no_answer_and_to_how_many_requests(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    failed = {"status": RunStatus.FAILED, "verdict": RunVerdict.QUARANTINED}
    silent = {"stopped": "no_answer", "stopped_host": "portal.example", "stopped_requests": 7}
    await _run(sessions, source_id, 3, **failed, stats=silent)
    paused = {"stopped": "pause", "stopped_host": "portal.example"}
    await _run(sessions, source_id, 2, **failed, stats=paused)
    runs = (await _read(sessions, source)).runs
    assert [(run.silent_host, run.silent_requests) for run in runs] == [
        ("portal.example", 7),
        ("", 0),
    ]


async def test_only_reading_all_files_again_is_the_work_of_the_run(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    bad = {"kind": RunKind.BACKFILL, "verdict": RunVerdict.QUARANTINED}
    first = await _run(sessions, source_id, 30, **bad)
    part = {REPARSE_OF: first, "reparse": {"selection": "recorded"}}
    await _run(sessions, source_id, 20, kind=RunKind.BACKFILL, stats=part)
    assert [run.whole for run in (await _read(sessions, source)).runs] == [False, False]
    every = {REPARSE_OF: first, "reparse": {"selection": "all", "from_staged": 0}}
    await _run(sessions, source_id, 10, kind=RunKind.BACKFILL, stats=every)
    assert [run.whole for run in (await _read(sessions, source)).runs] == [False, False, True]


async def test_a_rerun_counts_when_it_was_published(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    killed = await _run(sessions, source_id, 40, kind=RunKind.BACKFILL, verdict=None)
    stats = {"route": "feed", "window": ["2010-01-01", "2010-12-31"], "reuse": _reuse(killed, 9, 5)}
    again = {"kind": RunKind.BACKFILL, "stats": stats}
    await _run(sessions, source_id, 20, verdict=RunVerdict.QUARANTINED, **again)
    assert (await _read(sessions, source)).runs[0].met is None
    good = await _run(sessions, source_id, 10, **again)
    run = (await _read(sessions, source)).runs[0]
    assert run.met == (good, 9, 9) and run.redone_by == ()


ROUTES = _Routes(frozenset({"now"}), frozenset({"dates", "other", "now"}))
KILLED = {"route": None, "window": None}


def _reuse(of_run: int, staged: int, reused: int) -> dict[str, Any]:
    fetched = {"changed": 4, "not_staged": 9_268}
    return {"of_run": of_run, "staged": staged, "reused": reused, "fetched": fetched}


def _row(number: int, **more: Any) -> Any:
    values: dict[str, Any] = {
        "key": "eu",
        "kind": RunKind.BACKFILL,
        "rereads": None,
        "corrects": False,
        "reuse": None,
        "route": "dates",
        "window": ["2026-01-01", "2026-01-31"],
        "works": None,
    }
    return SimpleNamespace(id=number, **values | more)


@pytest.mark.parametrize(
    ("run", "later", "same"),
    [
        ({}, {}, True),
        ({}, {"window": ["2025-01-01", "2026-12-31"]}, True),
        ({}, {"window": ["2026-01-02", "2026-12-31"]}, False),
        ({}, {"route": "other"}, False),
        ({}, {"key": "nl"}, False),
        ({}, {"kind": RunKind.SCHEDULED}, False),
        ({}, {"rereads": 9}, False),
        ({}, {"corrects": True}, False),
        ({}, {"window": None, "works": ["a"]}, False),
        # What is in force, whatever the days say.
        ({"route": "now"}, {"route": "now", "window": ["2026-02-01", "2026-02-01"]}, True),
        ({"window": None, "works": ["a", "b"]}, {"window": None, "works": ["b", "a", "c"]}, True),
        ({"window": None, "works": ["a", "b"]}, {"window": None, "works": ["a"]}, False),
        ({"window": None, "works": ["a"]}, {}, False),
        # A run that was killed: only one that took over its files is known to be the same.
        ({"route": None, "window": None}, {}, False),
        # Its rerun met all its files, but nothing shows that these were all its work.
        (KILLED, {"reuse": _reuse(1, 100, 96)}, False),
        # The route is known, so it decides.
        ({}, {"route": "other", "reuse": _reuse(1, 100, 100)}, False),
    ],
)
def test_whether_a_later_backfill_did_the_same_work(
    run: dict[str, Any], later: dict[str, Any], same: bool
) -> None:
    assert redoes(_row(2, **later), _row(1, **run), ROUTES) is same
    assert not redoes(_row(1, **later), _row(2, **run), ROUTES)


async def test_the_work_of_a_backfill_and_the_command_that_does_it_again(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    january = {"route": "all", "window": ["2026-01-01", "2026-01-31"]}
    bad = {"kind": RunKind.BACKFILL, "verdict": RunVerdict.QUARANTINED}
    first = await _run(sessions, source_id, 30, stats=january, **bad)
    works = {"route": "all", "window": None, "works": ["a", "b", "c d"]}
    named = await _run(sessions, source_id, 28, stats=works, **bad)
    killed = await _run(sessions, source_id, 26, **bad | {"verdict": None})
    last = await _run(
        sessions, source_id, 4, stats=january | {"reuse": _reuse(killed, 103, 99)}, kind=bad["kind"]
    )
    found = {run.id: run for run in (await _read(sessions, source)).runs}
    assert {number: run.redone_by for number, run in found.items()} == {
        first: (last,),
        named: (),
        killed: (),
        last: (),
    }
    # It met 99 of the 100, and 4 that had changed since: of 103.
    assert found[killed].met == (last, 103, 103) and found[first].met is None
    start = "daily --route all"
    assert found[first].again == f"{start} --from 2026-01-01 --to 2026-01-31"
    assert found[named].again == f"{start} --works a b 'c d'"
    assert found[killed].again == ""
    assert found[last].work == "all, 2026-01-01 to 2026-01-31" and found[killed].work == ""
    assert found[named].work == "all, 3 named works"


def test_a_route_that_reads_what_is_in_force_is_asked_for_today() -> None:
    eu = next(source for source in Registry.discover() if source.key == "eu_cellar")
    routes = _Routes.of(eu)
    assert "sparql-consolidated-in-force" in routes.standing
    assert "sparql-oj-by-date" in routes.backfill - routes.standing
    row = _row(1, key="eu_cellar", route="sparql-acts-in-force")
    assert _again(row, routes, AT).endswith("--from 2026-12-29 --to 2026-12-29")
    assert _work(row, routes) == "sparql-acts-in-force"
    many = _row(1, works=[str(n) for n in range(11)])
    assert _again(many, ROUTES, AT) == "eu --route dates --works ID"
    assert _again(_row(1, works=["a", WORK]), ROUTES, AT) == "eu --route dates --works ID"
    assert _work(_row(1, works=["a"]), ROUTES) == "dates, 1 named work"


REGISTRY = Registry.discover()
WINDOW = (date(2025, 12, 16), date(2026, 6, 15))
WORK = "073cdea4-7056-4a11-be6d-fdeea2993000"


@pytest.mark.parametrize(
    "source", [one for one in REGISTRY if _Routes.of(one).backfill], ids=lambda one: one.key
)
def test_lawc_takes_the_command_that_starts_a_backfill_again(source: RegisteredSource) -> None:
    """Whatever route its row has: one started without `--route` has the source's daily route."""
    routes = _Routes.of(source)
    days = [day.isoformat() for day in WINDOW]
    rows = [
        _row(1, key=source.key, route=check_arguments(source, RunKind.BACKFILL, None, WINDOW, name))
        for name in (None, *sorted(routes.backfill))
    ]
    if isinstance(source.create(), CollectsNamedWorks):
        rows.append(_row(1, key=source.key, route="sparql", window=None, works=[WORK]))
    for row in rows:
        row.window = row.window and days
        # The owner puts the works in the place of `SOME`: no UUID is in the email.
        words = [WORK if word == SOME else word for word in shlex.split(_again(row, routes, AT))]
        args = cli._parser().parse_args(["backfill", *words])
        window = (args.start, args.end) if args.works is None else None
        chosen = check_arguments(source, RunKind.BACKFILL, None, window, args.route, args.works)
        assert chosen == row.route


@pytest.mark.parametrize(("key", "route"), [("nl_op", "sru"), ("nl_bwb", "sru-all")])
def test_a_backfill_without_a_route_reads_the_only_one_that_backfills(key: str, route: str) -> None:
    routes = _Routes.of(REGISTRY.get(key))
    without, named = _row(1, key=key, route="events"), _row(2, key=key, route=route)
    assert redoes(named, without, routes) and _work(without, routes).startswith(f"{route}, ")
    assert redoes(_row(3, key=key, route="events"), named, routes)
    # The EU has four such routes, so the tables cannot tell.
    eu = _Routes.of(REGISTRY.get("eu_cellar"))
    assert not redoes(_row(2, route="sparql"), _row(1, route="feed"), eu)


async def test_a_run_that_a_person_closed_and_one_that_starts_late(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    def closed(ago: float) -> dict[str, Any]:
        at = (AT - ago * HOUR).isoformat()
        return {CLOSED: {"by": "operator", "reason": "a trial", "at": at}}

    held = {"verdict": RunVerdict.HELD}
    await _run(sessions, source_id, 30, stats=closed(2), **held)
    await _run(sessions, source_id, 28, stats=closed(-1), **held)  # after this email
    await _run(sessions, source_id, 4, stats={STARTS_LATE: True})
    facts = await _read(sessions, source)
    assert [run.closed for run in facts.runs] == [AT - 2 * HOUR, None, None]
    assert [run.closed_why for run in facts.runs] == ["a trial", "", ""]
    assert [run.late for run in facts.runs] == [False, False, True]
    began = (AT - 80 * HOUR).isoformat()
    number = await _run(sessions, source_id, 3, stats={"since": began})
    (last,) = (run for run in (await _read(sessions, source)).runs if run.id == number)
    assert last.since == AT - 80 * HOUR


async def test_corrections_are_released_in_the_order_of_the_email(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    """With the real `release_run`, which refuses a correction once a newer one is published."""
    stats = {CORRECTS: {"documents": 9}}
    reason = "{} of 46900 published works changed or withdrawn (2%): a person looks first"
    for ago in (6, 5, 4):
        await _run(
            sessions,
            source_id,
            ago,
            kind=RunKind.BACKFILL,
            verdict=RunVerdict.HELD,
            verdict_reason=reason.format(int(ago * 100)),
            stats=stats,
        )
    email = build(await _read(sessions, source))
    (item,) = (item for item in email.needs if "correction" in item.title)
    assert item.wrong[:3] == (
        "3 corrections wait:",
        "Run 1 changes 600 documents.",
        "Run 2 changes 500 documents.",
    )
    released = [await release_run(sessions, int(command.split()[-1])) for command in item.commands]
    assert [outcome.verdict for outcome in released] == [RunVerdict.PUBLISHABLE] * 3


# --- daily runs that never came ---------------------------------------------------- #


def test_the_times_at_which_no_run_came() -> None:
    due = [datetime(2026, 12, day, 5, 30, tzinfo=UTC) for day in range(20, 26)]
    until = datetime(2026, 12, 25, 10, 0, tzinfo=UTC)
    came = [due[0] - timedelta(seconds=1), due[3] + 5 * HOUR]
    published = [due[0] + HOUR, due[3] + 6 * HOUR]
    found = missed_runs("daily", due, came, published, until)
    assert [(miss.due, miss.ended, miss.times) for miss in found] == [
        (due[1], due[3] + 6 * HOUR, 2),
        (due[4], None, 2),
    ]
    assert missed_runs("daily", due, due, due, until) == []
    assert missed_runs("daily", [], [], [], until) == []


async def test_a_daily_run_that_did_not_start(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    await _run(sessions, source_id, 28.5)
    await _run(sessions, source_id, 3, kind=RunKind.BACKFILL)
    facts = await _read(sessions, source)
    assert facts.scheduled == {"daily"}
    (miss,) = facts.missed
    assert (miss.due, miss.ended) == (AT - 4.5 * HOUR, None)
    await _run(sessions, source_id, 2, kind=RunKind.MANUAL, stats={STARTS_LATE: True})
    (miss,) = (await _read(sessions, source)).missed
    assert miss.ended is None  # that one read the last days only
    await _run(sessions, source_id, 1, kind=RunKind.MANUAL)
    assert (await _read(sessions, source)).missed == ()
    off = replace(source, config=source.config.model_copy(update={"enabled": False}))
    assert (await _read(sessions, off)).missed == ()


async def test_a_run_that_is_only_just_due_is_not_missed(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    await _run(sessions, source_id, 24.25)
    schedule = source.config.schedule.model_copy(update={"cron": "45 10 * * *"})
    late = replace(source, config=source.config.model_copy(update={"schedule": schedule}))
    assert (await _read(sessions, late)).missed == ()


async def test_a_source_that_never_ran_has_missed_nothing(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    await _run(sessions, source_id, 30, kind=RunKind.MANUAL)
    facts = await _read(sessions, source)
    assert (facts.missed, facts.scheduled) == ((), frozenset())


# --- documents, incidents and portals ---------------------------------------------- #


async def _store(
    sessions: Sessions, source_id: int, document: str, observed: datetime, run_id: int
) -> int:
    async with sessions.begin() as session:
        await session.merge(RawSnapshot(sha256="a" * 64, blob_key="a", size_bytes=1))
        work = Work(source_id=source_id, jurisdiction="nl", native_id=f"w-{document}", type="wet")
        session.add(work)
        await session.flush()
        version = Expression(
            work_id=work.id,
            native_id=document,
            language="nl",
            valid_from=AT.date(),
            source_declared=True,
            authoritative=True,
            observed_at=observed,
            source_url="https://x.test",
            retrieved_at=observed,
            raw_sha256="a" * 64,
            source_format="x",
            run_id=run_id,
        )
        session.add(version)
        await session.flush()
        return version.id


async def test_the_documents_that_published_runs_could_not_collect(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    stats = {
        "failed_expressions": [["v1", "x"], ["v2", "x"], ["old", "x"]],
        "look_back": {"failed_expressions": [["v3", "x"]]},
        "failed_documents": [
            {"native_id": "w1", "expression_native_id": "v1", "stage": "parse"},
            {"native_id": "w9", "stage": "fetch"},
            {"stage": "fetch"},
        ],
        "unpublished": {"missing": ["v4"]},
    }
    first = await _run(sessions, source_id, 28.5, stats=stats, failed_count=5)
    await _run(sessions, source_id, 4.5, stats=stats, failed_count=5)
    rejected = {"failed_documents": [{"native_id": "no"}]}
    held = {"verdict": RunVerdict.QUARANTINED, "failed_count": 1}
    await _run(sessions, source_id, 4, stats=rejected, **held)
    backfill = {"kind": RunKind.BACKFILL, "failed_count": 1}
    await _run(sessions, source_id, 4, stats=rejected, **backfill)
    await _store(sessions, source_id, "old", AT - 100 * HOUR, first)
    await _store(sessions, source_id, "v2", AT - 2 * HOUR, first)
    await _store(sessions, source_id, "v3", AT + HOUR, first)
    found = {document.document: document for document in (await _read(sessions, source)).missing}
    assert found.keys() == {"v1", "v2", "v3", "v4", "w9", "old"}
    assert {name for name, document in found.items() if document.held} == {"old"}
    assert {name for name, document in found.items() if document.why is Why.UNREADABLE} == {"v1"}
    assert {document.since for document in found.values()} == {AT - 28.4 * HOUR}
    arrived = {name: document.arrived for name, document in found.items() if document.arrived}
    assert arrived == {"v2": AT - 2 * HOUR}


LAW = "consolidated:32005R0396"
NEW = "b52403d1-f4aa-11f1-a9c0-01aa75ed71a1"


async def _add_law(sessions: Sessions, source_id: int, *versions: tuple[str, date]) -> None:
    async with sessions.begin() as session:
        await session.merge(RawSnapshot(sha256="a" * 64, blob_key="a", size_bytes=1))
        work = Work(source_id=source_id, jurisdiction="eu", native_id=LAW, type="x")
        session.add(work)
        await session.flush()
        for number, (language, start) in enumerate(versions):
            session.add(
                Expression(
                    work_id=work.id,
                    native_id=f"held-{number}.{language}",
                    language=language,
                    title=f"{language} {start.year}",
                    valid_from=start,
                    source_declared=True,
                    authoritative=True,
                    observed_at=AT - 90 * HOUR,
                    source_url="https://x.test",
                    retrieved_at=AT - 90 * HOUR,
                    raw_sha256="a" * 64,
                    source_format="x",
                )
            )


async def test_a_missing_version_is_told_with_its_law_and_what_we_have_of_it(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    """The shape of the run of 1 January 2027: one law in more languages, over a limit."""
    start, languages = "2027-01-29", ("nl", "en", "de")
    reason = "ParseError: the Formex ZIP member X.xml unpacks to 78450389 bytes, more than 33554432"
    stats: dict[str, Any] = {
        "failed_expressions": [[f"{NEW}.{one}", "parse", "d"] for one in languages],
        "failed_documents": [
            {
                "native_id": LAW,
                "expression_native_id": f"{NEW}.{one}",
                "stage": "parse",
                "reason": reason,
            }
            for one in languages
        ],
        "failed_versions": [
            [f"{NEW}.{one}", LAW, one, start, "02005R0396-20270129", "not_readable"]
            for one in languages
        ],
    }
    await _run(sessions, source_id, 4.5, stats=stats, failed_count=3)
    held = [("nl", date(2006, 2, 22)), ("nl", date(2008, 4, 10)), ("en", date(2008, 4, 10))]
    # In German we have one that is newer than the missing one.
    await _add_law(sessions, source_id, *held, ("de", date(2027, 3, 1)))
    found = {item.language: item for item in (await _read(sessions, source)).missing}
    assert found.keys() == set(languages)
    for item in found.values():
        assert (item.law, item.version, item.why) == (LAW, date(2027, 1, 29), Why.TOO_LARGE)
        assert item.size == (78_450_389, 33_554_432)
        assert item.named is not None and item.named.name == "en 2008"
        assert item.have == (
            ("de", date(2027, 3, 1)),
            ("en", date(2008, 4, 10)),
            ("nl", date(2008, 4, 10)),
        )
    assert {language for language, item in found.items() if item.newer} == {"nl", "en"}


async def test_what_the_run_does_not_say_is_in_the_table_of_missing_versions(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    """A document that an unpublished run had listed is known by its id only."""
    stats = {"unpublished": {"missing": [f"{NEW}.fr"]}}
    await _run(sessions, source_id, 4.5, stats=stats)
    async with sessions.begin() as session:
        session.add(
            MissingVersion(
                source_id=source_id,
                native_id=f"{NEW}.fr",
                work_native_id=LAW,
                language="fr",
                valid_from=date(2027, 1, 29),
                name="02005R0396-20270129",
                reason=MissingReason.NOT_COLLECTED,
            )
        )
    (item,) = (await _read(sessions, source)).missing
    assert (item.law, item.language, item.version) == (LAW, "fr", date(2027, 1, 29))
    assert item.why is Why.NOT_LISTED and not item.newer and not item.have


async def test_a_withdrawn_version_is_not_one_that_we_have(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    versions = [[f"{NEW}.nl", LAW, "nl", "2027-01-29", None, "not_readable"]]
    stats = {"failed_expressions": [[f"{NEW}.nl", "parse", "d"]], "failed_versions": versions}
    await _run(sessions, source_id, 4.5, stats=stats, failed_count=1)
    await _add_law(sessions, source_id, ("nl", date(2006, 2, 22)), ("nl", date(2008, 4, 10)))
    async with sessions.begin() as session:
        newest = select(Expression.id).where(Expression.valid_from == date(2008, 4, 10))
        gone, why = await session.scalar(newest), TombstoneReason.SOURCE_WITHDRAWN
        session.add(Tombstone(expression_id=gone, reason=why))
    (item,) = (await _read(sessions, source)).missing
    assert item.have == (("nl", date(2006, 2, 22)),)


def test_the_readers_word_a_file_that_is_too_large_as_the_email_expects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_xml, "MAX_ELEMENTS", 1)
    monkeypatch.setattr(xhtml, "MAX_BYTES", 1)
    body = io.BytesIO()
    with zipfile.ZipFile(body, "w") as packed:
        packed.writestr("a.xml", "<a/>")
    monkeypatch.setattr(formex, "MAX_MEMBER_SIZE", 1)
    for read in (
        lambda: _xml.check_elements(2, "file"),
        lambda: xhtml.read_xhtml(b"<html/>"),
        lambda: formex.FormexZip(body.getvalue()),
    ):
        with pytest.raises(ParseError) as error:
            read()
        assert _why("parse", f"ParseError: {error.value}") is Why.TOO_LARGE


def _a_removed_passage() -> None:
    stop._renamed(Element("Lid", wijzigactie="verwijder"), "stcrt-1")


def _the_act_of_78_mb() -> None:
    size = 78_450_389
    if size > formex.MAX_MEMBER_SIZE:
        msg = f"X.xml unpacks to {size} bytes, more than {formex.MAX_MEMBER_SIZE}"
        raise ParseError(msg)


STILL_TO_DO = {
    ("nl_op", Why.REMOVED): _a_removed_passage,
    ("eu_cellar", Why.TOO_LARGE): _the_act_of_78_mb,
}


@pytest.mark.parametrize(("planned", "read"), STILL_TO_DO.items())
def test_a_planned_repair_is_still_to_do(
    planned: tuple[str, Why], read: Callable[[], None]
) -> None:
    """Is this red after a repair? Then the email still promises it: take its sentence out of
    `PLANNED`, and its line out of `STILL_TO_DO`."""
    assert STILL_TO_DO.keys() == PLANNED.keys()
    with pytest.raises(ParseError) as error:
        read()
    assert _why("parse", f"ParseError: {error.value}") is planned[1]


FULL_DISK = "no temporary file for the response body: [Errno 28] No space left on device"


def test_the_fetch_layer_words_a_full_disk_as_the_email_expects() -> None:
    with pytest.raises(Exception, match="No space left") as error, _spool_errors():
        raise OSError(28, "No space left on device")
    assert str(error.value) == FULL_DISK


@pytest.mark.parametrize(
    ("stage", "reason", "why"),
    [
        ("parse", "the Formex ZIP member a.xml unpacks to 9 bytes, more than 8", Why.TOO_LARGE),
        ("parse", "the Formex ZIP member a unpacks to more than 8 bytes", Why.TOO_LARGE),
        ("parse", "the ZIP member a.tif expands 9 times (1 to 9 bytes), more than 8", "read"),
        ("parse", "the files include each other more than 4 deep", "read"),
        ("parse", "", "read"),
        ("schema_drift", "", "read"),
        ("too_large", "", Why.TOO_LARGE),
        ("fetch", "the body is over the 8 bytes limit", Why.TOO_LARGE),
        ("fetch", "fetch no_content for https://x.test/a: 204", Why.NOT_DELIVERED),
        ("fetch", f"fetch error for https://x.test/a: {FULL_DISK}", Why.UNKNOWN),
        ("hash_mismatch", "", Why.UNKNOWN),
    ],
)
def test_the_stage_and_the_reason_say_why(stage: str, reason: str, why: Why | str) -> None:
    assert _why(stage, reason) is (Why.UNREADABLE if why == "read" else why)


async def test_a_newer_version_that_failed_is_missing_until_we_have_it(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    async def told(changed: datetime | None = None, seen: datetime | None = None) -> Any:
        async with sessions.begin() as session:
            stored = await session.get_one(Expression, version)
            stored.retrieved_at = seen or stored.retrieved_at
            if changed is not None:
                session.add(
                    ChangeEvent(
                        kind=ChangeKind.MODIFIED,
                        work_id=stored.work_id,
                        expression_id=version,
                        run_id=first,
                        recorded_at=changed,
                    )
                )
        (document,) = (await _read(sessions, source)).missing
        assert document.held and not document.newer
        return document.since, document.failed, document.arrived

    first = await _run(sessions, source_id, 220)
    version = await _store(sessions, source_id, "known", AT - 220 * HOUR, first)
    failed = {"failed_expressions": [["known", "x"]]}
    for ago in (52.5, 28.5, 4.5):
        await _run(sessions, source_id, ago, stats=failed, failed_count=1)
    began, last = AT - 52.4 * HOUR, AT - 4.4 * HOUR
    assert await told(changed=AT - 219 * HOUR) == (began, last, None)
    # Got between two failures: the second one is about a version that is newer still.
    assert await told(seen=AT - 40 * HOUR) == (AT - 28.4 * HOUR, last, None)
    # What came after the moment of the email says nothing about it.
    assert await told(seen=AT + HOUR) == (began, last, None)
    # It is known only when we last had it from the portal, so its change says it better.
    assert await told(seen=AT - HOUR) == (began, last, AT - HOUR)
    assert await told(changed=AT - 2 * HOUR) == (began, last, AT - 2 * HOUR)


@pytest.mark.parametrize(
    ("reads", "came"),
    [
        ("what we had", False),  # a correction
        ("an older run", False),
        ("the run that failed", True),
    ],
)
async def test_only_the_file_that_failed_brings_a_newer_version(
    sessions: Sessions, source: RegisteredSource, source_id: int, reads: str, came: bool
) -> None:
    old = await _run(sessions, source_id, 220)
    version = await _store(sessions, source_id, "known", AT - 220 * HOUR, old)

    async def event(kind: ChangeKind, run_id: int, when: datetime) -> None:
        async with sessions.begin() as session:
            work_id = (await session.get_one(Expression, version)).work_id
            session.add(
                ChangeEvent(
                    kind=kind,
                    work_id=work_id,
                    expression_id=version,
                    run_id=run_id,
                    recorded_at=when,
                )
            )

    await event(ChangeKind.ADDED, old, AT - 220 * HOUR)
    failed = {"failed_expressions": [["known", "parse", None]]}
    bad = await _run(sessions, source_id, 28.5, stats=failed, failed_count=1)
    stats: dict[str, dict[str, Any]] = {
        "what we had": {CORRECTS: {"documents": 1}},
        "an older run": {REPARSE_OF: old},
        "the run that failed": {REPARSE_OF: bad},
    }
    fix = await _run(sessions, source_id, 10, kind=RunKind.BACKFILL, stats=stats[reads])
    await event(ChangeKind.MODIFIED, fix, AT - 9 * HOUR)
    (document,) = (await _read(sessions, source)).missing
    assert document.held and document.arrived == (AT - 9 * HOUR if came else None)


async def test_a_document_that_came_and_whose_newer_version_failed(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    failed = {"failed_expressions": [["late", "x"]]}
    first = await _run(sessions, source_id, 220.5, stats=failed, failed_count=1)
    await _store(sessions, source_id, "late", AT - 200 * HOUR, first)
    assert (await _read(sessions, source)).missing == ()  # an email before this one told it
    await _run(sessions, source_id, 4.5, stats=failed, failed_count=1)
    (document,) = (await _read(sessions, source)).missing
    assert (document.held, document.arrived) == (True, None)
    assert document.since == document.failed == AT - 4.4 * HOUR


async def test_a_document_of_a_released_run_came_when_it_was_released(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    failed = {"failed_expressions": [["v1", "x"]]}
    run_id = await _run(sessions, source_id, 28.5, stats=failed, failed_count=1)
    version = await _store(sessions, source_id, "v1", AT - 30 * HOUR, run_id)
    async with sessions.begin() as session:
        stored = await session.get_one(Expression, version)
        session.add(
            ChangeEvent(
                kind=ChangeKind.ADDED,
                work_id=stored.work_id,
                expression_id=version,
                run_id=run_id,
                recorded_at=AT - HOUR,
            )
        )
    (document,) = (await _read(sessions, source)).missing
    assert document.arrived == AT - HOUR


async def _incident(sessions: Sessions, run_id: int, key: str, **values: Any) -> None:
    async with sessions.begin() as session:
        session.add(
            Incident(
                **{
                    "key": key,
                    "source_key": "daily",
                    "state": IncidentState.HEALED,
                    "run_id": run_id,
                    "last_run_id": run_id,
                    "reason": "x",
                    "opened_at": AT - 40 * HOUR,
                    "updated_at": AT + 3 * HOUR,
                }
                | values
            )
        )


async def test_the_incidents_of_the_period(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    run_id = await _run(sessions, source_id, 41)
    await _incident(sessions, run_id, "before", closed_at=AT - 30 * HOUR)
    await _incident(sessions, run_id, "today", closed_at=AT - HOUR)
    await _incident(sessions, run_id, "after", closed_at=AT + HOUR)
    await _incident(sessions, run_id, "new", opened_at=AT + HOUR, closed_at=AT + 2 * HOUR)
    await _incident(sessions, run_id, "open", state=IncidentState.UNHEALED)
    found = {i.key: (i.state, i.closed) for i in (await _read(sessions, source)).incidents}
    assert found == {
        "today": (IncidentState.HEALED, AT - HOUR),
        "after": (IncidentState.OPEN, None),
        "open": (IncidentState.UNHEALED, None),
    }


async def test_the_portals_that_are_closed_now(
    sessions: Sessions, source: RegisteredSource, source_id: int
) -> None:
    async with sessions.begin() as session:
        for host, closed in ((HOST, AT - HOUR), ("later.example.test", AT + HOUR)):
            session.add(FetchHost(host=host, closed_at=closed, closed_by="x", closed_reason="x"))
    facts = await _read(sessions, source)
    assert [portal.host for portal in facts.closed] == [HOST] and facts.closed_known
    (problem,) = problems(facts)
    assert problem.command == lawc("rates", "show", HOST)
    past = await _read(sessions, source, now=AT + timedelta(days=2))
    assert (past.closed, past.closed_known) == ((), False)


def test_every_source_we_collect_has_a_short_name() -> None:
    assert set(Registry.discover().keys()) == NAMES.keys()
    assert NAMES["uk_fca_handbook"] == "FCA Handbook"
    assert NAMES["uk_govuk"] == "GOV.UK"
    names = [info.name for info in source_infos(Registry.discover())]
    assert "Dutch laws" in names and len(set(names)) == len(names)

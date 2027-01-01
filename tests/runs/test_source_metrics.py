"""What Prometheus sees of every source, read from the tables (W66)."""

import json
import re
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from prometheus_client import generate_latest
from prometheus_client.registry import CollectorRegistry
from sqlalchemy import event, func, insert, select, text, update
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from lawc.collectors.registry import RegisteredSource, Registry
from lawc.db.models import (
    Expression,
    FetchOutcome,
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
from lawc.db.models.copies import FetchCopy
from lawc.db.models.fetch import FetchHost, FetchSlot
from lawc.db.models.staging import StagedItem, StagedItemKind
from lawc.runs.cancel import cancel_run
from lawc.runs.copies import GAVE_WAY
from lawc.runs.jobs import run_lock
from lawc.runs.locking import SourceLock, source_lock
from lawc.runs.reparse import REPARSE_OF
from lawc.runs.service import RunEnvironment, _close_abandoned
from lawc.runs.source_metrics import (
    ALERTED,
    COUNTED,
    COUNTED_AT,
    DAYS,
    FACTS,
    KIND_CODES,
    PUBLISHED_BEFORE,
    RECENT_RUNS,
    RECOUNT,
    RESULT_CODES,
    UNKNOWN,
    SourceFigures,
    _collected,
    count_documents,
    day_code,
    run_code,
    show_facts,
    show_sources,
)

EU = "publications.europa.eu"
NOW = datetime(2026, 12, 29, 11, 0, tzinfo=UTC)
STATE = "lawc_source_state"
DAY = "lawc_source_day"
RUNS = "lawc_source_day_runs"
SO_FAR = "lawc_run_documents"
MARKER = "Jansen-te-Utrecht"
Sessions = async_sessionmaker[AsyncSession]


@pytest.fixture
async def engine(fresh_database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    async with engine.begin() as connection:
        await connection.execute(text("DELETE FROM fetch_host_event"))
    yield engine
    await engine.dispose()


@pytest.fixture
def sessions(engine: AsyncEngine) -> Sessions:
    return async_sessionmaker(engine)


@pytest.fixture
def figures() -> SourceFigures:
    return SourceFigures(CollectorRegistry())


def _source(
    toy: RegisteredSource, key: str = "daily", *, enabled: bool = True, cron: str = "30 6 * * *"
) -> RegisteredSource:
    schedule = toy.config.schedule.model_copy(update={"cron": cron, "timezone": "Europe/Amsterdam"})
    config = toy.config.model_copy(update={"key": key, "enabled": enabled, "schedule": schedule})
    return replace(toy, key=key, config=config)


async def _run(sessions: Sessions, source: str = "daily", **values: Any) -> int:
    """A published daily run of `source` that ended an hour ago, unless `values` says more."""
    async with sessions.begin() as session:
        row = await session.scalar(select(Source).where(Source.key == source))
        if row is None:
            row = Source(key=source, name=source, jurisdiction="nl")
            session.add(row)
            await session.flush()
        finished = NOW - timedelta(hours=1)
        run = Run(
            **{
                "source_id": row.id,
                "kind": RunKind.SCHEDULED,
                "status": RunStatus.SUCCEEDED,
                "verdict": RunVerdict.PUBLISHABLE,
                "started_at": NOW - timedelta(hours=2),
                "finished_at": finished,
                "parsed_count": 10,
                "changed_count": 4,
                "failed_count": 1,
                "stats": {"unverified": 2},
            }
            | values
        )
        session.add(run)
        await session.flush()
        return run.id


async def _stage(sessions: Sessions, run_id: int, count: int) -> None:
    async with sessions.begin() as session:
        await session.execute(
            insert(StagedItem),
            [
                {
                    "run_id": run_id,
                    "kind": StagedItemKind.WITHDRAWAL,
                    "native_id": f"item-{number}",
                    "ref": {},
                }
                for number in range(count)
            ],
        )


async def _at_work(
    engine: AsyncEngine, sessions: Sessions, source: str = "daily"
) -> AbstractAsyncContextManager[SourceLock]:
    """The source's run lock, which a live run holds until its publish ends."""
    async with sessions() as session:
        source_id = await session.scalar(select(Source.id).where(Source.key == source))
    assert source_id is not None
    return source_lock(engine, source_id, source)


def seen(figures: SourceFigures, name: str, **labels: str) -> dict[tuple[str, ...], float]:
    """The metric's series with these labels, by their other labels in order."""
    return {
        tuple(value for key, value in sample.labels.items() if key not in labels): sample.value
        for family in figures.collect()
        for sample in family.samples
        if sample.name == name and labels.items() <= sample.labels.items()
    }


@pytest.mark.parametrize(
    ("verdict", "reason", "state", "check"),
    [
        (RunVerdict.PUBLISHABLE, "fine", "published", "none"),
        (
            RunVerdict.HELD,
            "3 of 37 fetched documents (8%, limit 5%) are unverified: the rest",
            "held",
            "unverified",
        ),
        (
            RunVerdict.QUARANTINED,
            "the run failed before discovery finished",
            "rejected",
            "completion",
        ),
        (RunVerdict.BLOCKED, "the source refused 1 request", "refused", "blocked"),
    ],
)
async def test_a_source_shows_its_latest_judged_run(
    verdict: RunVerdict,
    reason: str,
    state: str,
    check: str,
    sessions: Sessions,
    figures: SourceFigures,
    toy: RegisteredSource,
) -> None:
    await _run(sessions, verdict=RunVerdict.QUARANTINED, verdict_reason="older")
    run_id = await _run(sessions, verdict=verdict, verdict_reason=reason)
    await _run(sessions, verdict=None, status=RunStatus.CANCELLED)  # never judged
    await show_sources(sessions, [_source(toy)], [], figures, NOW)
    assert seen(figures, STATE) == {("daily", "daily at 06:30", state, check): 1}
    assert seen(figures, "lawc_source_state_run_id") == {("daily",): run_id}


async def test_a_release_in_another_process_is_seen_and_the_old_state_goes(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    run_id = await _run(sessions, verdict=RunVerdict.HELD)
    await show_sources(sessions, [_source(toy)], [], figures, NOW)
    assert seen(figures, "lawc_source_last_published_timestamp_seconds") == {}
    async with sessions.begin() as session:
        await session.execute(
            update(Run).where(Run.id == run_id).values(verdict=RunVerdict.PUBLISHABLE)
        )
    await show_sources(sessions, [_source(toy)], [], figures, NOW)
    assert seen(figures, STATE) == {("daily", "daily at 06:30", "published", "none"): 1}
    finished = (NOW - timedelta(hours=1)).timestamp()
    assert seen(figures, "lawc_source_last_published_timestamp_seconds") == {("daily",): finished}


EARLY, LATE = "2026-12-25T05:30:00+00:00", "2026-12-26T05:30:00+00:00"


def _stats(since: str | None = EARLY, window: list[str] | None = None, **more: Any) -> Any:
    return {"route": "events", "since": since, "window": window} | more


@pytest.mark.parametrize(
    ("held", "later", "waits"),
    [
        # The next daily run starts from the last published one, so it reads the same days.
        ({"stats": _stats()}, {"stats": _stats()}, False),
        ({"stats": _stats()}, {"stats": _stats(LATE)}, True),
        ({"stats": _stats(LATE)}, {"stats": _stats(EARLY)}, False),
        ({"stats": _stats()}, {"stats": _stats(route="sru")}, True),
        ({"stats": _stats()}, {"stats": _stats(), "verdict": RunVerdict.QUARANTINED}, True),
        ({"stats": _stats()}, {"stats": _stats(None)}, True),
        # A backfill is not read again by a daily run.
        ({"kind": RunKind.BACKFILL, "stats": _stats()}, {"stats": _stats()}, True),
        (
            {"kind": RunKind.BACKFILL, "stats": _stats(None, ["2026-01-02", "2026-01-05"])},
            {"kind": RunKind.BACKFILL, "stats": _stats(None, ["2026-01-01", "2026-01-05"])},
            False,
        ),
        (
            {"kind": RunKind.BACKFILL, "stats": _stats(None, ["2026-01-02", "2026-01-05"])},
            {"kind": RunKind.BACKFILL, "stats": _stats(None, ["2026-01-03", "2026-01-09"])},
            True,
        ),
        # What a later run failed to read can be what the held one waits with.
        ({"stats": _stats()}, {"stats": _stats(), "failed_count": 1}, True),
        # `lawc reparse` copies the run's route and window, and reads only what had failed.
        (
            {"kind": RunKind.BACKFILL, "stats": _stats(None, ["2026-01-02", "2026-01-05"])},
            {
                "kind": RunKind.BACKFILL,
                "stats": _stats(None, ["2026-01-02", "2026-01-05"], **{REPARSE_OF: 1}),
            },
            True,
        ),
        # Works that were named have no window to compare.
        (
            {"kind": RunKind.BACKFILL, "stats": _stats(None, works=["a"])},
            {"kind": RunKind.BACKFILL, "stats": _stats(None, works=["a"])},
            True,
        ),
        ({"stats": _stats(corrects={})}, {"stats": _stats()}, True),
        # A run that got too little can lack what the held one found.
        ({"stats": _stats()}, {"stats": _stats(short={"why": "empty"})}, True),
        ({"stats": _stats()}, {"stats": _stats(start_moved={"count": 3})}, True),
        ({"stats": _stats(corrects={})}, {"stats": _stats(corrects={})}, False),
        # `lawc release` refuses a correction older than a published one, failures or not.
        (
            {"stats": _stats(corrects={})},
            {"stats": _stats(corrects={}), "failed_count": 1},
            False,
        ),
    ],
)
async def test_a_held_run_that_still_waits_is_shown_behind_a_later_run(
    held: dict[str, Any],
    later: dict[str, Any],
    waits: bool,
    sessions: Sessions,
    figures: SourceFigures,
    toy: RegisteredSource,
) -> None:
    held_id = await _run(sessions, verdict=RunVerdict.HELD, **held)
    await _run(sessions, "other", stats=_stats())  # of another source: it overtakes nothing
    later_id = await _run(sessions, **{"failed_count": 0} | later)
    await show_sources(sessions, [_source(toy)], [], figures, NOW)
    [state] = {state for _, _, state, _ in seen(figures, STATE)}
    assert (state == "held") is waits
    shown = held_id if waits else later_id
    assert seen(figures, "lawc_source_state_run_id") == {("daily",): shown}


CLOSING = {"closed": {"by": "operator", "reason": "not needed", "at": NOW.isoformat()}}


async def test_a_held_run_that_a_person_closed_waits_no_more(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    async def shown() -> tuple[str, float | None]:
        await show_sources(sessions, [_source(toy)], [], figures, NOW)
        [state] = {state for _, _, state, _ in seen(figures, STATE)}
        return state, seen(figures, "lawc_source_state_run_id").get(("daily",))

    closed = await _run(sessions, verdict=RunVerdict.HELD, stats=CLOSING)
    assert await shown() == ("none", None)  # the only one that was judged
    good = await _run(sessions)
    last = await _run(sessions, verdict=RunVerdict.HELD, stats=CLOSING)
    assert await shown() == ("published", good)
    waits = await _run(sessions, verdict=RunVerdict.HELD)
    assert await shown() == ("held", waits)
    async with sessions.begin() as session:
        await session.execute(update(Run).where(Run.id == waits).values(stats=CLOSING))
        # Released after all: as any run that was released.
        released = {"verdict": RunVerdict.PUBLISHABLE}
        await session.execute(update(Run).where(Run.id == last).values(**released))
    assert await shown() == ("published", last)
    assert closed < good


@pytest.mark.parametrize("verdict", [RunVerdict.QUARANTINED, RunVerdict.BLOCKED])
async def test_a_failed_run_that_a_person_closed_is_still_the_state(
    verdict: RunVerdict, sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    await _run(sessions)
    bad = await _run(sessions, verdict=verdict, stats=CLOSING)
    await show_sources(sessions, [_source(toy)], [], figures, NOW)
    assert seen(figures, "lawc_source_state_run_id") == {("daily",): bad}


def _listed(*again: str, other: tuple[str, ...] = (), cut: bool = False) -> Any:
    return _stats(listed={"again": list(again), "other": list(other), "cut": cut})


@pytest.mark.parametrize(
    ("later", "waits"),
    [
        (_listed("A", "C", other=("B",)), False),
        (_listed("A", "C"), True),
        (_listed("A", "C", cut=True), True),  # its row cannot say whether it listed B
        (_stats(), True),
    ],
)
async def test_a_held_run_waits_until_all_that_it_listed_came_back(
    later: dict[str, Any],
    waits: bool,
    sessions: Sessions,
    figures: SourceFigures,
    toy: RegisteredSource,
) -> None:
    """A few documents that did not come back do not make the later run short."""
    held = _listed("A", other=("B",))
    held_id = await _run(sessions, verdict=RunVerdict.HELD, stats=held)
    later_id = await _run(sessions, failed_count=0, stats=later)
    await show_sources(sessions, [_source(toy)], [], figures, NOW)
    shown = held_id if waits else later_id
    assert seen(figures, "lawc_source_state_run_id") == {("daily",): shown}


async def test_every_registered_source_shows_scheduled_or_not(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    await _run(sessions, "eu", kind=RunKind.BACKFILL)
    await _run(sessions, "gone")  # no longer registered
    sources = [
        _source(toy, "eu", enabled=False),
        _source(toy, "new"),
        _source(toy, "weekly", cron="0 5 * * 1"),
    ]
    await show_sources(sessions, sources, [], figures, NOW)
    assert set(seen(figures, STATE)) == {
        ("eu", "by hand", "published", "none"),
        ("new", "daily at 06:30", "none", "none"),
        ("weekly", "on a schedule", "none", "none"),
    }


async def test_the_figures_of_a_day_by_kind_and_nothing_is_dropped(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    await _run(sessions)
    await _run(sessions, verdict=RunVerdict.HELD)  # read, but it published no change
    await _run(sessions, kind=RunKind.MANUAL)
    await _run(sessions, kind=RunKind.BACKFILL, parsed_count=500)
    await _run(sessions, kind=RunKind.BACKFILL, stats={"corrects": {}}, parsed_count=30_000)
    await show_sources(sessions, [_source(toy)], [], figures, NOW)
    today = "2026-12-29"
    assert seen(figures, DAY, day=today, figure="documents") == {
        ("daily", "scheduled"): 20,
        ("daily", "manual"): 10,
        ("daily", "backfill"): 500,
        ("daily", "correction"): 30_000,
    }
    scheduled = seen(figures, DAY, day=today, kind="scheduled", source="daily")
    assert scheduled == {("documents",): 20, ("changed",): 4, ("failed",): 2, ("unverified",): 4}


async def test_the_runs_of_a_day_by_result(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    for verdict in RunVerdict:
        await _run(sessions, verdict=verdict)
    await _run(sessions, verdict=None, status=RunStatus.CANCELLED)
    await _run(sessions, verdict=None, status=RunStatus.FAILED)  # its process died
    await _run(sessions, verdict=None, finished_at=NOW - timedelta(days=1, hours=1))
    await show_sources(sessions, [_source(toy)], [], figures, NOW)
    assert seen(figures, RUNS, day="2026-12-29", source="daily") == {
        ("published",): 1,
        ("held",): 1,
        ("rejected",): 1,
        ("refused",): 1,
        ("stopped",): 2,
    }
    assert seen(figures, RUNS, day="2026-12-28", result="stopped") == {("daily",): 1}


async def test_a_day_is_amsterdams_and_one_without_a_run_is_zero(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    before = datetime(2026, 12, 28, 22, 59, tzinfo=UTC)  # 23:59 CET
    await _run(sessions, started_at=before, finished_at=before)
    after = datetime(2026, 12, 28, 23, 1, tzinfo=UTC)  # 00:01 CET, the next day
    await _run(sessions, started_at=before, finished_at=after, parsed_count=7)
    await show_sources(sessions, [_source(toy)], [], figures, NOW)
    documents = seen(figures, DAY, source="daily", kind="scheduled", figure="documents")
    assert len(documents) == DAYS
    assert documents["2026-12-28",] == 10
    assert documents["2026-12-29",] == 7
    assert documents["2026-12-27",] == 0


async def test_at_midnight_in_amsterdam_the_oldest_day_goes_and_a_new_one_comes(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    await _run(sessions)
    sources = [_source(toy)]
    for now, first, last in (
        (datetime(2026, 12, 29, 22, 59, tzinfo=UTC), "2026-12-16", "2026-12-29"),
        (datetime(2026, 12, 29, 23, 1, tzinfo=UTC), "2026-12-17", "2026-12-30"),
    ):
        await show_sources(sessions, sources, [EU], figures, now)
        for name in (DAY, RUNS, "lawc_fetch_host_requests"):
            days = {
                sample.labels["day"]
                for family in figures.collect()
                for sample in family.samples
                if sample.name == name
            }
            assert (min(days), max(days), len(days)) == (first, last, DAYS), name


async def test_a_run_whose_process_was_killed_is_not_being_collected(
    engine: AsyncEngine, sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    """Its row says `running` until the source's next run, which can be weeks away."""
    await _run(sessions, status=RunStatus.RUNNING, verdict=None, finished_at=None)
    await _run(sessions, "other")
    async with await _at_work(engine, sessions, "other"):
        await show_sources(sessions, [_source(toy)], [], figures, NOW)
    assert seen(figures, SO_FAR) == {}
    async with await _at_work(engine, sessions):
        await show_sources(sessions, [_source(toy)], [], figures, NOW)
    assert seen(figures, SO_FAR) == {("daily", "scheduled"): 0}


async def test_a_running_run_counts_what_it_staged(
    engine: AsyncEngine, sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    run_id = await _run(
        sessions,
        kind=RunKind.BACKFILL,
        status=RunStatus.RUNNING,
        verdict=None,
        finished_at=None,
        parsed_count=0,
    )
    for staged, total in ((3, 3), (2, 5), (0, 5)):
        if staged:
            await _stage(sessions, run_id, staged)
        async with await _at_work(engine, sessions):
            await show_sources(sessions, [_source(toy)], [], figures, NOW)
        assert seen(figures, SO_FAR) == {("daily", "backfill"): total}
    started = (NOW - timedelta(hours=2)).timestamp()
    name = "lawc_run_started_timestamp_seconds"
    assert seen(figures, name) == {("daily", "backfill"): started}


async def test_a_row_that_commits_late_is_counted_within_ten_minutes(
    engine: AsyncEngine, sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    """Its id is lower than one already counted. Between two whole counts only new rows are read."""
    run_id = await _run(sessions, status=RunStatus.RUNNING, verdict=None, finished_at=None)
    lowest: list[int] = []

    def note(*args: Any) -> None:
        if "FROM staged_item" in args[2]:
            lowest.append(args[3]["id_1"])

    event.listen(engine.sync_engine, "before_cursor_execute", note)
    async with sessions() as late:
        late.add(StagedItem(run_id=run_id, kind=StagedItemKind.WITHDRAWAL, native_id="a", ref={}))
        await late.flush()  # it has its id, and is not committed
        async with sessions() as other:
            row = {"run_id": run_id, "kind": StagedItemKind.WITHDRAWAL, "native_id": "b", "ref": {}}
            await other.execute(insert(StagedItem), [row])
            await other.commit()
        lowest.clear()
        async with await _at_work(engine, sessions):
            await show_sources(sessions, [_source(toy)], [], figures, NOW)
        await late.commit()
    assert seen(figures, SO_FAR) == {("daily", "scheduled"): 1}
    async with await _at_work(engine, sessions):
        await show_sources(sessions, [_source(toy)], [], figures, NOW + timedelta(minutes=1))
        assert seen(figures, SO_FAR) == {("daily", "scheduled"): 1}
        await show_sources(sessions, [_source(toy)], [], figures, NOW + RECOUNT)
    assert seen(figures, SO_FAR) == {("daily", "scheduled"): 2}
    assert [bound > 0 for bound in lowest] == [False, True, False]


async def test_a_run_that_is_being_published_is_going_on_until_it_is_judged(
    engine: AsyncEngine, sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    run_id = await _run(
        sessions, verdict=None, status=RunStatus.RUNNING, finished_at=None, parsed_count=0
    )
    await _stage(sessions, run_id, 6)
    async with await _at_work(engine, sessions):
        await show_sources(sessions, [_source(toy)], [], figures, NOW)
    assert seen(figures, SO_FAR) == {("daily", "scheduled"): 6}
    async with sessions.begin() as session:  # it ended; a figure below 6 would read as a new run
        ended = {"status": RunStatus.SUCCEEDED, "finished_at": NOW, "parsed_count": 5}
        await session.execute(update(Run).where(Run.id == run_id).values(**ended))
    await show_sources(sessions, [_source(toy)], [], figures, NOW)
    assert seen(figures, SO_FAR) == {("daily", "scheduled"): 6}
    assert seen(figures, RUNS) == {}
    async with sessions.begin() as session:
        await session.execute(
            update(Run).where(Run.id == run_id).values(verdict=RunVerdict.PUBLISHABLE)
        )
    await show_sources(sessions, [_source(toy)], [], figures, NOW)
    assert seen(figures, SO_FAR) == {}
    assert seen(figures, RUNS, day="2026-12-29", result="published") == {("daily",): 1}


async def test_two_runs_of_one_kind_going_on_give_one_series(
    engine: AsyncEngine, sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    """Prometheus refuses a whole scrape in which a series comes twice."""
    await _run(sessions, verdict=None, parsed_count=5)
    await _run(sessions, verdict=None, status=RunStatus.RUNNING, finished_at=None)
    async with await _at_work(engine, sessions):
        await show_sources(sessions, [_source(toy)], [], figures, NOW)
    [family] = [family for family in figures.collect() if family.name == SO_FAR]
    assert [sample.value for sample in family.samples] == [0]


async def test_the_requests_per_day_and_when_a_portal_was_last_asked(
    sessions: Sessions, figures: SourceFigures
) -> None:
    asked = NOW - timedelta(hours=5)
    async with sessions.begin() as session:
        session.add(FetchHost(host=EU, last_at=asked))
        for minutes, rate in ((5, 40), (5, 48), (60, 40)):
            at = NOW - timedelta(minutes=minutes)
            session.add(FetchSlot(host=EU, started_at=at, rate_per_minute=rate, requests=100))
    await show_sources(sessions, [], [EU, "never.asked"], figures, NOW)
    requests = "lawc_fetch_host_requests"
    assert seen(figures, requests, day="2026-12-29") == {(EU,): 300, ("never.asked",): 0}
    assert seen(figures, requests, day="2026-12-28") == {(EU,): 0, ("never.asked",): 0}
    name = "lawc_fetch_host_asked_timestamp_seconds"
    assert seen(figures, name) == {(EU,): asked.timestamp()}


async def test_no_text_from_the_database_reaches_prometheus(
    sessions: Sessions, toy: RegisteredSource
) -> None:
    """A reason can quote a document, and nl_op's name private people."""
    registry = CollectorRegistry()
    figures = SourceFigures(registry)
    for verdict in RunVerdict:
        for reason in (MARKER, f"the run failed before discovery finished ({MARKER})"):
            await _run(
                sessions, verdict=verdict, verdict_reason=reason, error=MARKER,
                stats={"unverified": 1, "failed_documents": [{"error": MARKER}]},
            )  # fmt: skip
            await show_sources(sessions, [_source(toy)], [EU], figures, NOW)
            shown = generate_latest(registry).decode()
            assert "lawc_source_state{" in shown
            assert MARKER not in shown


async def test_a_reading_that_fails_leaves_everything_as_it_was(
    engine: AsyncEngine, sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    await _run(sessions)
    await show_sources(sessions, [_source(toy)], [EU], figures, NOW)
    before = [sample for family in figures.collect() for sample in family.samples]
    await _run(sessions, verdict=RunVerdict.HELD)
    async with engine.begin() as connection:  # the last table that is read
        await connection.execute(text("ALTER TABLE fetch_slot RENAME TO away"))
    with pytest.raises(Exception, match="fetch_slot"):
        await show_sources(sessions, [_source(toy)], [EU], figures, NOW + timedelta(minutes=1))
    assert [sample for family in figures.collect() for sample in family.samples] == before
    assert seen(figures, "lawc_source_read_timestamp_seconds") == {(): NOW.timestamp()}
    assert await _count(sessions) == 2


def test_a_reading_that_ends_late_does_not_replace_a_newer_one(figures: SourceFigures) -> None:
    figures.show([("lawc_source_state_run_id", ("daily",), 2)], read_at=20)
    figures.show([("lawc_source_state_run_id", ("daily",), 1)], read_at=10)
    assert seen(figures, "lawc_source_state_run_id") == {("daily",): 2}
    figures.show([], read_at=0)  # a worker starts
    assert seen(figures, "lawc_source_read_timestamp_seconds") == {(): 0}


async def _count(sessions: Sessions) -> int:
    async with sessions() as session:
        return await session.scalar(select(func.count()).select_from(Run)) or 0


# --- W67: what each source is, its documents and its last runs -------------------------- #

RESULT = "lawc_source_day_result"
RECENT = "lawc_source_recent"
DAILY = "lawc_source_last_daily_timestamp_seconds"
DOCUMENTS = "lawc_source_documents"
TEXTS = "lawc_source_texts"
TODAY = "2026-12-29"


def _about(source: RegisteredSource, **about: Any) -> RegisteredSource:
    config = source.config
    changed = config.about.model_copy(update=about)
    return replace(source, config=config.model_copy(update={"about": changed}))


def test_the_facts_of_a_source_come_from_its_settings(toy: RegisteredSource) -> None:
    facts = SourceFigures(CollectorRegistry(), FACTS, None)
    show_facts([_about(_source(toy), languages=("Dutch", "English"))], facts)
    [family] = [family for family in facts.collect() if family.name == "lawc_source_info"]
    [sample] = family.samples
    assert (sample.value, sample.labels) == (
        1,
        {
            "source": "daily",
            "name": "Toy laws",
            "country": "Nowhere",
            "holds": "Toy acts",
            "about": "A tiny source for the framework's own tests.",
            "publisher": "The tests",
            "languages": "Dutch, English",
            "website": "https://www.toy.example.test",
            "site": "toy.example.test",
        },
    )
    assert seen(facts, "lawc_source_portal") == {("daily", "toy.example.test"): 1}


HELD, REJECTED = RunVerdict.HELD, RunVerdict.QUARANTINED


@pytest.mark.parametrize(
    ("verdicts", "code"),
    [
        ([], 0),
        ([RunVerdict.PUBLISHABLE], 1),
        ([HELD], 2),
        ([REJECTED], 3),
        ([RunVerdict.BLOCKED], 4),
        ([None], 5),
        ([REJECTED, RunVerdict.PUBLISHABLE], 1),
        ([RunVerdict.PUBLISHABLE, REJECTED], 13),
        ([RunVerdict.PUBLISHABLE, HELD], 12),
        ([RunVerdict.PUBLISHABLE, None], 15),
        ([HELD, REJECTED], 3),
    ],
)
async def test_the_last_run_of_a_day_decides_and_an_earlier_published_one_still_shows(
    verdicts: list[RunVerdict | None],
    code: int,
    sessions: Sessions,
    figures: SourceFigures,
    toy: RegisteredSource,
) -> None:
    ended = [NOW - timedelta(minutes=60 - number) for number in range(len(verdicts))]
    # The one that ended last has the lowest id: the end decides, not the start.
    for verdict, finished in reversed(list(zip(verdicts, ended, strict=True))):
        status = RunStatus.SUCCEEDED if verdict else RunStatus.CANCELLED
        await _run(sessions, verdict=verdict, status=status, finished_at=finished)
    await show_sources(sessions, [_source(toy)], [], figures, NOW)
    shown = seen(figures, RESULT, source="daily")
    assert shown.pop((TODAY,)) == code
    assert len(shown) == 6
    assert set(shown.values()) == {0}


async def test_a_run_going_on_does_not_change_the_result_of_the_day(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    await _run(sessions)
    await _run(sessions, verdict=None, finished_at=NOW - timedelta(minutes=1))  # publishing
    await show_sources(sessions, [_source(toy)], [], figures, NOW)
    assert seen(figures, RESULT, source="daily")[(TODAY,)] == 1


async def test_only_a_published_daily_run_counts_as_the_last_daily_one(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    """A run by hand yesterday evening must not hide that this morning's run did not come."""
    daily = NOW - timedelta(days=2)
    await _run(sessions, finished_at=daily)
    await _run(sessions, kind=RunKind.MANUAL)
    await _run(sessions, kind=RunKind.BACKFILL)
    await _run(sessions, verdict=REJECTED)
    await show_sources(sessions, [_source(toy)], [], figures, NOW)
    assert seen(figures, DAILY) == {("daily",): daily.timestamp()}


async def test_the_last_ten_runs_the_newest_first(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    for ago in range(12, 1, -1):
        begun = NOW - timedelta(days=ago)
        await _run(sessions, started_at=begun, finished_at=begun + timedelta(minutes=5))
    begun = NOW - timedelta(hours=2)
    last = await _run(
        sessions, kind=RunKind.MANUAL, verdict=REJECTED, started_at=begun, failed_count=3
    )
    await _run(sessions, "another")
    await show_sources(sessions, [_source(toy)], [], figures, NOW)
    shown = seen(figures, RECENT, source="daily")
    assert {nth for nth, _ in shown} == {f"{nth:02}" for nth in range(1, RECENT_RUNS + 1)}
    assert {figure: value for (nth, figure), value in shown.items() if nth == "01"} == {
        "run": last * 100 + 23,
        "started": begun.timestamp(),
        "seconds": 3600,
        "documents": 10,
        "changed": 0,  # nothing of a rejected run is published
        "failed": 3,
    }
    assert shown["02", "seconds"] == 300
    assert shown["02", "changed"] == 4
    assert shown["02", "run"] % 100 == 11


async def test_a_run_going_on_is_the_newest_with_its_time_so_far(
    engine: AsyncEngine, sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    run_id = await _run(
        sessions, kind=RunKind.BACKFILL, status=RunStatus.RUNNING, verdict=None,
        finished_at=None, parsed_count=0,
    )  # fmt: skip
    await _stage(sessions, run_id, 3)
    async with await _at_work(engine, sessions):
        await show_sources(sessions, [_source(toy)], [], figures, NOW)
        shown = seen(figures, RECENT, source="daily", nth="01")
    assert shown[("run",)] == run_id * 100 + 36
    assert (shown[("seconds",)], shown[("documents",)]) == (7200, 3)
    # Its process is killed: the row still says `running`, and nobody knows when it ended.
    await show_sources(sessions, [_source(toy)], [], figures, NOW)
    shown = seen(figures, RECENT, source="daily", nth="01")
    assert shown[("run",)] == run_id * 100 + 35
    assert ("seconds",) not in shown


@pytest.mark.parametrize("closed_by", ["the next run", "hand"])
async def test_a_killed_run_has_no_figures_that_nobody_knows(
    closed_by: str,
    engine: AsyncEngine,
    sessions: Sessions,
    figures: SourceFigures,
    toy: RegisteredSource,
) -> None:
    """Whoever closes its row does it later, and what it had read was never written down."""
    run_id = await _run(
        sessions, kind=RunKind.BACKFILL, status=RunStatus.RUNNING, verdict=None,
        started_at=NOW - timedelta(days=3), finished_at=None, parsed_count=0, failed_count=0,
        stats={},
    )  # fmt: skip
    await _stage(sessions, run_id, 3)
    if closed_by == "hand":
        await cancel_run(engine, sessions, run_id)
    else:
        async with sessions() as session:
            source_id = await session.scalar(select(Run.source_id).where(Run.id == run_id))
        assert source_id is not None
        await _close_abandoned(
            cast(RunEnvironment, SimpleNamespace(session_factory=sessions)), source_id
        )
    async with sessions() as session:
        run = await session.get_one(Run, run_id)
        assert run.finished_at is not None
    later = run.finished_at + timedelta(minutes=1)
    await show_sources(sessions, [_source(toy)], [], figures, later)
    assert seen(figures, RECENT, source="daily", nth="01") == {
        ("run",): run_id * 100 + 35,
        ("started",): (NOW - timedelta(days=3)).timestamp(),
        ("changed",): 0,
    }


async def test_a_run_that_a_person_stopped_keeps_the_figures_it_wrote_itself(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    await _run(
        sessions, status=RunStatus.CANCELLED, verdict=None, error="cancelled",
        stats={"route": "changes"},
    )  # fmt: skip
    await show_sources(sessions, [_source(toy)], [], figures, NOW)
    shown = seen(figures, RECENT, source="daily", nth="01")
    assert (shown[("seconds",)], shown[("documents",)], shown[("failed",)]) == (3600, 10, 1)


def test_every_source_with_a_schedule_is_collected_daily() -> None:
    """Only a daily source can be late on the dashboard. Another schedule needs a rule there
    first (`runs=~"daily.*"` in "What needs a look")."""
    for source in Registry.discover().enabled():
        # One that only keeps copies has the alert "daily copy missed", which counts on a day too.
        assert _collected(source).startswith(("daily at ", "copied at ")), source.key


@pytest.mark.parametrize(
    ("zone", "says"),
    [("Europe/Amsterdam", "at 06:30"), ("Europe/London", "at 06:30 London time")],
)
def test_a_daily_time_names_its_zone_when_it_is_not_ours(
    toy: RegisteredSource, zone: str, says: str
) -> None:
    source = _source(toy, cron="30 6 * * *")
    schedule = source.config.schedule.model_copy(update={"timezone": zone})
    for copies, first in ((False, "daily"), (True, "copied")):
        update = {"schedule": schedule, "collect_only": copies}
        changed = replace(source, config=source.config.model_copy(update=update))
        assert _collected(changed) == f"{first} {says}"


async def test_a_correction_is_a_kind_of_its_own(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    run_id = await _run(sessions, kind=RunKind.BACKFILL, stats={"corrects": 1})
    await show_sources(sessions, [_source(toy)], [], figures, NOW)
    assert seen(figures, RECENT, source="daily", nth="01")[("run",)] == run_id * 100 + 41


def test_every_code_comes_apart_again_as_the_panels_do_it() -> None:
    kinds, results = {**KIND_CODES, "new": UNKNOWN}, {**RESULT_CODES, "new": UNKNOWN}
    for codes in (kinds, results):
        assert len(set(codes.values())) == len(codes)
        assert set(codes.values()) <= set(range(1, 10))
    for run_id in (1, 99, 12_345_678):
        for kind, kind_code in kinds.items():
            for result, result_code in results.items():
                code = run_code(run_id, kind, result)
                assert float(code) == code  # Prometheus keeps a float
                assert (code // 100, code // 10 % 10, code % 10) == (run_id, kind_code, result_code)
    for result, result_code in results.items():
        assert day_code([result]) == result_code
        published = 0 if result == "published" else PUBLISHED_BEFORE
        assert day_code(["published", result]) == published + result_code
        assert day_code(["rejected", result]) == result_code
    assert day_code([]) == 0
    assert set(KIND_CODES) == {*(kind.value for kind in RunKind), "correction"}


async def _work(
    sessions: Sessions,
    number: int,
    kind: str,
    *languages: str,
    source: str = "daily",
    withdrawn: bool = False,
    gone: tuple[str, ...] = (),
) -> None:
    """A work with one text per language; `gone` names the texts that are withdrawn."""
    async with sessions.begin() as session:
        row = await session.scalar(select(Source).where(Source.key == source))
        if row is None:
            row = Source(key=source, name=source, jurisdiction="nl")
            session.add(row)
        sha = f"{number:064x}"
        session.add(RawSnapshot(sha256=sha, blob_key=sha, size_bytes=1))
        await session.flush()
        work = Work(source_id=row.id, native_id=f"w{number}", type=kind, jurisdiction="nl")
        session.add(work)
        await session.flush()
        if withdrawn:
            session.add(Tombstone(work_id=work.id, reason=TombstoneReason.SOURCE_WITHDRAWN))
        for language in languages:
            expression = Expression(
                work_id=work.id,
                language=language,
                native_id="1",
                valid_from=NOW.date(),
                source_declared=True,
                authoritative=True,
                source_url="https://toy.example.test/1",
                retrieved_at=NOW,
                raw_sha256=sha,
                source_format="toy",
            )
            session.add(expression)
            await session.flush()
            if language in gone:
                session.add(
                    Tombstone(expression_id=expression.id, reason=TombstoneReason.SOURCE_WITHDRAWN)
                )


@pytest.fixture
def counts() -> SourceFigures:
    return SourceFigures(CollectorRegistry(), COUNTED, COUNTED_AT)


async def test_the_documents_and_texts_by_type_without_what_is_withdrawn(
    sessions: Sessions, counts: SourceFigures, toy: RegisteredSource
) -> None:
    source = _about(_source(toy), types={"wet": "Act", "verdrag": "Treaty"})
    await _work(sessions, 1, "wet", "nl", "en")
    await _work(sessions, 2, "wet", "nl", "en", gone=("en",))
    await _work(sessions, 3, "wet", "nl", withdrawn=True)
    await _work(sessions, 4, f"soort-{MARKER}", "nl")
    await _work(sessions, 5, "a-second-new-one", "nl", "en")
    await _work(sessions, 6, "wet", "nl", source="not-registered")
    await count_documents(sessions, [source], counts, NOW)
    # `verdrag` has none, and so no series.
    assert seen(counts, DOCUMENTS) == {("daily", "wet", "Act"): 2, ("daily", "other", "other"): 2}
    assert seen(counts, TEXTS) == {("daily", "wet", "Act"): 3, ("daily", "other", "other"): 3}
    assert seen(counts, COUNTED_AT) == {(): NOW.timestamp()}
    registry = CollectorRegistry()
    registry.register(counts)
    assert MARKER not in generate_latest(registry).decode()


async def test_a_count_that_fails_leaves_the_last_one_with_its_age(
    empty_database_url: str, sessions: Sessions, counts: SourceFigures, toy: RegisteredSource
) -> None:
    source = _about(_source(toy), types={"wet": "Act"})
    await _work(sessions, 1, "wet", "nl")
    await count_documents(sessions, [source], counts, NOW)
    broken = create_async_engine(empty_database_url, poolclass=NullPool)
    with pytest.raises(ProgrammingError):
        await count_documents(
            async_sessionmaker(broken), [source], counts, NOW + timedelta(hours=1)
        )
    await broken.dispose()
    assert seen(counts, DOCUMENTS) == {("daily", "wet", "Act"): 1}
    assert seen(counts, COUNTED_AT) == {(): NOW.timestamp()}


async def test_the_counts_time_limit_ends_with_its_transaction(
    fresh_database_url: str, counts: SourceFigures, toy: RegisteredSource
) -> None:
    """A run that gets the same connection from the pool must not inherit it."""
    engine = create_async_engine(fresh_database_url, pool_size=1, max_overflow=0)
    during: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def look(connection: Any, cursor: Any, statement: str, *_: Any) -> None:
        if "tombstone" in statement:
            cursor.execute("SHOW statement_timeout")
            during.append(cursor.fetchone()[0])

    try:
        async with engine.connect() as connection:
            before = await connection.scalar(text("SHOW statement_timeout"))
            pid = await connection.scalar(text("SELECT pg_backend_pid()"))
        await count_documents(async_sessionmaker(engine), [toy], counts, NOW)
        async with engine.connect() as connection:
            assert await connection.scalar(text("SELECT pg_backend_pid()")) == pid
            assert await connection.scalar(text("SHOW statement_timeout")) == before
    finally:
        await engine.dispose()
    assert during == ["50s"]


async def test_a_source_has_a_small_and_fixed_number_of_new_series(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    """69, 1 per portal and 2 per type, whatever happened (docs/health.md §7.2)."""
    for _ in range(15):
        await _run(sessions)
    await show_sources(sessions, [_source(toy)], [], figures, NOW)
    facts = SourceFigures(CollectorRegistry(), FACTS, None)
    show_facts([_source(toy)], facts)
    new = [seen(figures, name) for name in (RESULT, RECENT, DAILY)]
    new += [seen(facts, name) for name in FACTS]
    assert len(toy.config.hosts) == 1
    assert sum(map(len, new)) == 69 + 1


# --- W77: what the lists of a source lacked -------------------------------------------- #

START = "lawc_source_start_timestamp_seconds"
LACKING = "lawc_source_lacking"
EMPTY_DAYS = "lawc_source_empty_weekdays"
NEVER = "lawc_source_never_came_back"
NEW_FAILURES = "lawc_source_new_failures"
EMPTY = {"short": {"why": "empty", "due": 3, "back": 0, "missing": []}}
TOO_FEW = {"short": {"why": "missing", "due": 30, "back": 20, "missing": ["W1"]}}


async def _days_ago(sessions: Sessions, days: float, **values: Any) -> datetime:
    """A published daily run that started so long before NOW, which is a Tuesday."""
    begun = NOW - timedelta(days=days)
    finished = begun + timedelta(minutes=10)
    values = {"started_at": begun, "finished_at": finished, "stats": {}} | values
    values = {"discovered_count": 0 if values["stats"] is EMPTY else 20} | values
    await _run(sessions, "daily", **values)
    return begun


async def test_the_start_is_that_of_the_last_run_that_moved_it(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    whole = await _days_ago(sessions, 16, stats={"route": "changes"})
    await _days_ago(sessions, 5, stats=TOO_FEW)
    await _days_ago(sessions, 4, stats=EMPTY)
    await _days_ago(sessions, 3, verdict=RunVerdict.HELD)
    await _days_ago(sessions, 2, verdict=RunVerdict.QUARANTINED)
    await _days_ago(sessions, 1, stats={"route": "all"})  # not the primary route
    await _days_ago(sessions, 0.5, kind=RunKind.BACKFILL)
    await show_sources(sessions, [_source(toy)], [], figures, NOW)
    assert seen(figures, START) == {("daily",): whole.timestamp()}


async def test_a_short_list_shows_until_a_run_is_whole_again(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    source = _source(toy)
    await _days_ago(sessions, 5)
    await show_sources(sessions, [source], [], figures, NOW)
    assert seen(figures, LACKING) == {("daily",): 0}
    await _days_ago(sessions, 4, stats=TOO_FEW)
    await _days_ago(sessions, 3, stats=EMPTY)  # an empty Saturday does not make up for it
    await show_sources(sessions, [source], [], figures, NOW)
    assert seen(figures, LACKING) == {("daily",): 10}
    await _days_ago(sessions, 2)
    await show_sources(sessions, [source], [], figures, NOW)
    assert seen(figures, LACKING) == {("daily",): 0}


async def test_empty_weekdays_in_a_row_are_counted_and_weekends_are_not(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    source = _source(toy)
    await _days_ago(sessions, 6)  # Wednesday
    for days in (5, 4, 3, 2, 1, 0.9):  # Thursday to Monday, and a second run on Monday
        await _days_ago(sessions, days, stats=EMPTY)
    await show_sources(sessions, [source], [], figures, NOW)
    assert seen(figures, EMPTY_DAYS) == {("daily",): 3}
    await _days_ago(sessions, 0.5, stats=TOO_FEW)  # it found something, so the row is broken
    await show_sources(sessions, [source], [], figures, NOW)
    assert seen(figures, EMPTY_DAYS) == {("daily",): 0}


async def test_an_empty_weekday_counts_also_when_documents_were_due(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    nothing = {"short": {"why": "missing", "due": 30, "back": 0, "missing": ["W1"]}}
    await _days_ago(sessions, 6)  # Wednesday
    for days in (5, 4, 1):  # Thursday, Friday and Monday
        await _days_ago(sessions, days, stats=nothing, discovered_count=0)
    await show_sources(sessions, [_source(toy)], [], figures, NOW)
    assert seen(figures, EMPTY_DAYS) == {("daily",): 3}
    assert seen(figures, LACKING) == {("daily",): 30}


async def test_documents_that_never_came_back_show_until_the_next_whole_run(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    source = _source(toy)
    moved = {"start_moved": {"days": 7, "count": 12, "missing": ["W1"]}}
    await _days_ago(sessions, 2, stats=moved)
    await show_sources(sessions, [source], [], figures, NOW)
    assert seen(figures, NEVER) == {("daily", "7"): 12}
    await _days_ago(sessions, 1)
    await show_sources(sessions, [source], [], figures, NOW)
    assert seen(figures, NEVER) == {}


async def test_only_documents_that_did_not_fail_the_day_before_are_new_failures(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    def failed(*ids: str, back: tuple[str, ...] = (), unnamed: tuple[str, ...] = ()) -> Any:
        return {
            "failed_expressions": [[name, "fetch", "x"] for name in ids],
            "failed_documents": [
                {"native_id": name, "expression_native_id": None} for name in unnamed
            ],
            "look_back": {"failed_expressions": [[name, "parse", "x"] for name in back]},
        }

    source = _source(toy)
    await _days_ago(sessions, 4, stats=failed("A"))
    await show_sources(sessions, [source], [], figures, NOW)
    assert seen(figures, NEW_FAILURES) == {("daily",): 1}
    await _days_ago(sessions, 3, stats=failed("A", "B", back=("C",), unnamed=("D",)))
    await _days_ago(sessions, 2.5, kind=RunKind.BACKFILL, stats=failed("E"))
    await _days_ago(sessions, 2.4, status=RunStatus.FAILED, verdict=RunVerdict.QUARANTINED)
    await show_sources(sessions, [source], [], figures, NOW)
    assert seen(figures, NEW_FAILURES) == {("daily",): 3}
    await _days_ago(sessions, 2, stats=failed("B", "C", unnamed=("D",)))
    await show_sources(sessions, [source], [], figures, NOW)
    assert seen(figures, NEW_FAILURES) == {("daily",): 0}


async def test_a_document_that_only_unpublished_runs_listed_is_a_new_failure_once(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    source, gone = _source(toy), {"unpublished": {"count": 2, "missing": ["X", "Y"]}}
    await _days_ago(sessions, 3)
    await _days_ago(sessions, 2, stats=gone | {"short": {"why": "missing", "due": 0, "back": 0}})
    await show_sources(sessions, [source], [], figures, NOW)
    assert seen(figures, NEW_FAILURES) == {("daily",): 2}
    await _days_ago(sessions, 1, stats=gone)  # it read the same days, and moves on
    await show_sources(sessions, [source], [], figures, NOW)
    assert seen(figures, NEW_FAILURES) == {("daily",): 0}


async def test_a_failure_after_a_run_that_was_not_published_is_new(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    """The usual order after trouble: the quarantined run failed on the same documents, and
    no alert spoke of them."""
    failed = {"failed_expressions": [["B", "parse", "x"]]}
    await _days_ago(sessions, 4)
    await _days_ago(sessions, 3, verdict=RunVerdict.QUARANTINED, stats=failed)
    await _days_ago(sessions, 2, verdict=RunVerdict.HELD, stats=failed)
    await _days_ago(sessions, 1, stats=failed)
    await show_sources(sessions, [_source(toy)], [], figures, NOW)
    assert seen(figures, NEW_FAILURES) == {("daily",): 1}


@pytest.mark.parametrize("why", ["late", "empty", "missing"])
async def test_a_failure_before_a_run_that_got_too_little_is_not_new_again(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource, why: str
) -> None:
    failed = {"failed_expressions": [["B", "parse", "x"]]}
    await _days_ago(sessions, 3, stats=failed)
    await _days_ago(sessions, 2, stats={"short": {"why": why, "due": 0, "back": 0}})
    await _days_ago(sessions, 1, stats=failed)
    await show_sources(sessions, [_source(toy)], [], figures, NOW)
    assert seen(figures, NEW_FAILURES) == {("daily",): 0}


async def test_a_source_that_never_had_a_whole_run_has_figures_too(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    first = await _days_ago(sessions, 5, stats=EMPTY)  # Thursday
    await _days_ago(sessions, 4, stats=EMPTY)
    await _days_ago(sessions, 1, stats=EMPTY)
    await show_sources(sessions, [_source(toy)], [], figures, NOW)
    assert seen(figures, START) == {("daily",): first.timestamp()}
    assert seen(figures, EMPTY_DAYS) == {("daily",): 3}


async def test_a_run_with_a_later_start_changes_no_figure_of_the_lists(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    late = {"short": {"why": "late", "due": 0, "back": 0, "missing": []}}
    whole = await _days_ago(sessions, 5)  # Thursday
    await _days_ago(sessions, 4, stats=TOO_FEW)
    await _days_ago(sessions, 1, stats=late)
    await show_sources(sessions, [_source(toy)], [], figures, NOW)
    assert seen(figures, START) == {("daily",): whole.timestamp()}
    assert seen(figures, LACKING) == {("daily",): 10}
    assert seen(figures, EMPTY_DAYS) == {("daily",): 0}


async def test_a_source_without_a_schedule_has_no_figures_that_an_alert_reads(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    await _days_ago(sessions, 40, stats=TOO_FEW)
    await _days_ago(sessions, 41)
    await show_sources(sessions, [_source(toy, enabled=False)], [], figures, NOW)
    assert all(seen(figures, name) == {} for name in ALERTED)
    await show_sources(sessions, [_source(toy)], [], figures, NOW)
    assert seen(figures, START) != {}


# --- a source that only keeps daily copies (W4) ------------------------------------------- #

LAST_COPY = "lawc_source_last_copy_timestamp_seconds"
COPIES_SINCE = "lawc_source_copies_since_timestamp_seconds"
COPY_FAILED = "lawc_source_copy_failed_requests"
COPY_FIGURES = "lawc_source_copies"


def _copying(toy: RegisteredSource, *, enabled: bool = True) -> RegisteredSource:
    source = _source(toy, enabled=enabled)
    return replace(source, config=source.config.model_copy(update={"collect_only": True}))


async def _copy_run(sessions: Sessions, *, days: int = 0, **values: Any) -> int:
    """A run that kept a complete copy `days` ago, unless `copies` says more."""
    copies = {"complete": True, "requests": 7, "failed": 0, "new_bytes": 900} | values.pop(
        "copies", {}
    )
    ended = NOW - timedelta(days=days, hours=1)
    return await _run(
        sessions,
        **{
            "verdict": None,
            "parsed_count": 0,
            "changed_count": 0,
            "started_at": ended - timedelta(hours=1),
            "finished_at": ended,
            "stats": {"copies": copies},
        }
        | values,
    )


async def test_a_source_that_keeps_copies_shows_its_last_complete_one_and_their_growth(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    await _copy_run(sessions, days=2)
    await _copy_run(sessions, days=1)
    await _copy_run(sessions, copies={"complete": False, "failed": 3, "requests": 5})
    await show_sources(sessions, [_copying(toy)], [], figures, NOW)
    ended = NOW - timedelta(days=1, hours=1)
    assert seen(figures, LAST_COPY) == {("daily",): ended.timestamp()}
    assert seen(figures, COPY_FAILED) == {("daily",): 3}
    answers = seen(figures, COPY_FIGURES, source="daily", figure="requests")
    assert (answers["2026-12-29",], answers["2026-12-28",], answers["2026-12-26",]) == (5, 7, 0)
    new = seen(figures, COPY_FIGURES, source="daily", figure="new_bytes")
    assert (new["2026-12-29",], len(new)) == (900, DAYS)
    # Once there is a whole copy, nobody asks since when one is missing.
    assert seen(figures, COPIES_SINCE) == {}


async def test_before_its_first_complete_copy_a_source_shows_since_when_one_is_missing(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    await _copy_run(sessions, days=3, copies={"complete": False, "failed": 1})
    await _copy_run(sessions, days=2, copies={"complete": False, "failed": 2})
    await show_sources(sessions, [_copying(toy)], [], figures, NOW)
    assert seen(figures, LAST_COPY) == {}
    began = NOW - timedelta(days=3, hours=2)
    assert seen(figures, COPIES_SINCE) == {("daily",): began.timestamp()}
    assert seen(figures, COPY_FAILED) == {("daily",): 2}


async def _queue(sessions: Sessions, source: str = "daily", status: str = "todo") -> None:
    """A run of the source that waits for the worker, or that it is making."""
    async with sessions.begin() as session:
        await session.execute(
            text(
                "INSERT INTO procrastinate_jobs (queue_name, task_name, lock, status) "
                "VALUES ('runs', 'x', :lock, CAST(:status AS procrastinate_job_status))"
            ),
            {"lock": run_lock(source), "status": status},
        )


CUT = {"complete": False, "why": ["the run did not reach its end"]}


@pytest.mark.parametrize(
    ("whole", "turn", "after", "job", "shown"),
    [
        (1, 0, None, "todo", True),
        (1, 0, None, "doing", True),
        (1, 0, None, "succeeded", False),  # nothing goes on from it
        (1, 0, CUT, "todo", True),  # a deploy cut the next turn short
        (2, 0, None, "todo", False),  # yesterday has no copy: that one was missed
        (1, 1, None, "todo", False),  # the day of the turn is over
        (None, 0, None, "todo", False),  # a first copy
        (1, 0, {"complete": True}, "todo", False),
    ],
)
async def test_a_copy_that_takes_turns_is_shown_while_only_todays_is_missing(
    sessions: Sessions,
    figures: SourceFigures,
    toy: RegisteredSource,
    whole: int | None,
    turn: int,
    after: dict[str, Any] | None,
    job: str,
    shown: bool,
) -> None:
    if whole is not None:
        await _copy_run(sessions, days=whole)
    await _copy_run(sessions, days=turn, copies={"complete": False, "why": [GAVE_WAY]})
    if after is not None:
        await _copy_run(sessions, copies=after)
    await _queue(sessions, status=job)
    await _queue(sessions, "another")
    await show_sources(sessions, [_copying(toy)], [], figures, NOW)
    assert seen(figures, "lawc_source_copy_takes_turns") == ({("daily",): 1} if shown else {})


async def test_a_killed_run_says_nothing_of_its_failed_requests(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    await _copy_run(sessions, days=1, copies={"complete": False, "failed": 4})
    await _run(
        sessions,
        status=RunStatus.FAILED,
        verdict=None,
        stats={"copies": {"goes_on_from": [], "began": "2026-12-29T09:00:00+00:00"}},
    )
    await show_sources(sessions, [_copying(toy)], [], figures, NOW)
    assert seen(figures, COPY_FAILED) == {("daily",): 4}


async def test_copies_count_in_no_figure_about_published_runs(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    await _copy_run(sessions)
    await show_sources(sessions, [_copying(toy)], [], figures, NOW)
    assert seen(figures, STATE) == {("daily", "copied at 06:30", "none", "none"): 1}
    for name in (DAY, RUNS, SO_FAR, "lawc_source_recent", "lawc_source_start_timestamp_seconds"):
        assert seen(figures, name) == {}, name
    assert set(seen(figures, "lawc_source_day_result").values()) == {0}
    for name in ("lawc_source_lacking", "lawc_source_new_failures"):
        assert seen(figures, name) == {}, name


@pytest.mark.parametrize("read", [True, False], ids=["its copies are read", "hidden"])
async def test_the_compared_texts_count_once_the_copies_are_read(
    read: bool,
    sessions: Sessions,
    figures: SourceFigures,
    toy: RegisteredSource,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reading publishes texts as any run does, and its daily runs are still copies."""
    name = "lawc_source_differing_texts"

    async def texts(session: AsyncSession, source: RegisteredSource) -> list[Any]:
        return [(name, (source.key,), 2)]

    monkeypatch.setattr("lawc.runs.source_metrics._texts", texts)
    await _copy_run(sessions)
    source = _copying(toy)
    source = replace(source, config=source.config.model_copy(update={"read_copies": read}))
    await show_sources(sessions, [source], [], figures, NOW)
    assert seen(figures, name) == ({("daily",): 2} if read else {})
    assert set(seen(figures, LAST_COPY)) == {("daily",)}
    assert seen(figures, STATE) == {("daily", "copied at 06:30", "none", "none"): 1}


@pytest.mark.parametrize("published", [True, False], ids=["published", "not yet"])
async def test_a_source_that_publishes_has_no_figure_about_copies(
    published: bool, sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    """Also one that kept copies before its reader came, from the moment of the switch on."""
    await _copy_run(sessions, days=3)
    if published:
        await _run(sessions)
    await show_sources(sessions, [_source(toy)], [], figures, NOW)
    for name in (LAST_COPY, COPIES_SINCE, COPY_FAILED, COPY_FIGURES):
        assert seen(figures, name) == {}, name


async def test_a_source_that_is_collected_by_hand_has_no_copy_to_miss(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    await _copy_run(sessions)
    await show_sources(sessions, [_copying(toy, enabled=False)], [], figures, NOW)
    assert seen(figures, LAST_COPY) == {}
    assert seen(figures, STATE) == {("daily", "copied by hand", "none", "none"): 1}


async def test_copies_from_before_the_source_published_do_not_count(
    sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    """Publishing, then copying again: an old copy would raise the alert on the first day."""
    await _copy_run(sessions, days=9)
    earlier = NOW - timedelta(days=4)
    await _run(sessions, started_at=earlier, finished_at=earlier + timedelta(hours=1))
    await show_sources(sessions, [_copying(toy)], [], figures, NOW)
    for name in (LAST_COPY, COPIES_SINCE, COPY_FAILED):
        assert seen(figures, name) == {}, name
    await _copy_run(sessions, days=1)
    await show_sources(sessions, [_copying(toy)], [], figures, NOW + timedelta(minutes=1))
    assert set(seen(figures, LAST_COPY)) == {("daily",)}


async def test_a_copying_run_that_goes_on_counts_its_answers(
    engine: AsyncEngine, sessions: Sessions, figures: SourceFigures, toy: RegisteredSource
) -> None:
    run_id = await _run(
        sessions,
        status=RunStatus.RUNNING,
        verdict=None,
        finished_at=None,
        stats={"copies": {"goes_on_from": []}},
    )
    async with sessions.begin() as session:
        source_id = await session.scalar(select(Run.source_id).where(Run.id == run_id))
        for number in range(3):
            session.add(
                FetchCopy(
                    run_id=run_id,
                    source_id=source_id,
                    request_key=f"https://x.test/{number}",
                    outcome=FetchOutcome.NOT_FOUND,
                    status=404,
                    fetched_at=NOW,
                )
            )
    async with await _at_work(engine, sessions):
        await show_sources(sessions, [_copying(toy)], [], figures, NOW)
    assert seen(figures, SO_FAR) == {("daily", "scheduled"): 3}


FAILED = "1 request got no answer"
ALERTS = Path(__file__).resolve().parents[2] / "deploy" / "grafana" / "alerts" / "health.json"


@pytest.mark.parametrize(
    ("whole_ended", "why", "fires"),
    [
        (timedelta(hours=25), FAILED, False),
        (timedelta(hours=31), FAILED, True),
        (timedelta(hours=31), GAVE_WAY, False),
        (timedelta(hours=55), GAVE_WAY, True),
    ],
    ids=["an hour late", "one day missed", "it takes turns", "yesterday's was missed as well"],
)
async def test_a_missed_day_raises_the_alert(
    whole_ended: timedelta,
    why: str,
    fires: bool,
    sessions: Sessions,
    figures: SourceFigures,
    toy: RegisteredSource,
) -> None:
    """With the worker's own reading of the tables, and the query and limit of the rule's file."""
    ended = NOW - whole_ended
    await _copy_run(sessions, started_at=ended - timedelta(hours=1), finished_at=ended)
    await _copy_run(sessions, copies={"complete": False, "why": [why]})  # today's run
    await _queue(sessions)
    await show_sources(sessions, [_copying(toy)], [], figures, NOW)
    [rule] = [
        rule
        for group in json.loads(ALERTS.read_text())["groups"]
        for rule in group["rules"]
        if rule["uid"] == "lawc-source-copy-missed"
    ]
    query, threshold = (part["model"] for part in rule["data"])
    first, second, turns = re.findall(r"max_over_time\((\w+)\[10m\]\)", query["expr"])
    assert query["expr"].startswith("(time() - (")
    assert ")) / 3600 unless on (source) max by (source) (" in query["expr"]
    shown = seen(figures, first) or seen(figures, second)  # PromQL's `or`, for one source
    hours = (NOW.timestamp() - shown["daily",]) / 3600
    [condition] = threshold["conditions"]
    assert condition["evaluator"]["type"] == "gt"
    shown_by_query = not seen(figures, turns)  # PromQL's `unless`, for one source
    assert (shown_by_query and hours > condition["evaluator"]["params"][0]) is fires

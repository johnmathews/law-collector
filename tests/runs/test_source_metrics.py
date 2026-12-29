"""What Prometheus sees of every source, read from the tables (W66)."""

from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from prometheus_client import generate_latest
from prometheus_client.registry import CollectorRegistry
from sqlalchemy import event, func, insert, select, text, update
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Run, RunKind, RunStatus, RunVerdict, Source
from lawc.db.models.fetch import FetchHost, FetchSlot
from lawc.db.models.staging import StagedItem, StagedItemKind
from lawc.runs.locking import SourceLock, source_lock
from lawc.runs.reparse import REPARSE_OF
from lawc.runs.source_metrics import DAYS, RECOUNT, SourceFigures, show_sources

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

"""What Prometheus sees of the database, the job queue and the requests to the portals."""

import asyncio
import subprocess
import sys
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from procrastinate import App, PsycopgConnector
from prometheus_client import CollectorRegistry
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from lawc.config import Settings
from lawc.db.models.fetch import FetchSlot
from lawc.runs.jobs import conninfo_from_url
from lawc.runs.machine_metrics import (
    BIGGEST,
    QUEUES,
    READ,
    REST,
    machine_figures,
    program_of,
    show_machine,
)
from lawc.runs.source_metrics import SourceFigures
from lawc.runs.worker import queue_workers

Sessions = async_sessionmaker[AsyncSession]
AT_ONCE = {"runs": 1, "webhooks": 4}
EU = "publications.europa.eu"


@pytest.fixture
async def sessions(fresh_database_url: str) -> AsyncIterator[Sessions]:
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    yield async_sessionmaker(engine)
    await engine.dispose()


@pytest.fixture
def figures() -> SourceFigures:
    return machine_figures(CollectorRegistry())


async def read(
    sessions: Sessions, figures: SourceFigures, now: datetime | None = None
) -> dict[str, dict[tuple[str, ...], float]]:
    """One reading: each metric's values by its labels."""
    await show_machine(sessions, [EU], AT_ONCE, figures, now)
    return shown_by(figures)


def shown_by(figures: SourceFigures) -> dict[str, dict[tuple[str, ...], float]]:
    shown: dict[str, dict[tuple[str, ...], float]] = {name: {} for name in READ}
    for family in figures.collect():
        for sample in family.samples:
            shown[sample.name][tuple(sample.labels.values())] = sample.value
    return shown


async def job(
    session: AsyncSession,
    queue: str,
    status: str,
    *,
    events: dict[str, timedelta] | None = None,
    due: timedelta | None = None,
) -> int:
    """A job of `queue`; `events` and `due` say how long ago, negative for what is to come."""
    now = datetime.now(UTC)
    job_id: int = await session.scalar(
        text(
            "INSERT INTO procrastinate_jobs (queue_name, task_name, status, scheduled_at) "
            "VALUES (:queue, 'test', CAST(:status AS procrastinate_job_status), :at) RETURNING id"
        ),
        {"queue": queue, "status": status, "at": None if due is None else now - due},
    )
    # The queue's own triggers wrote events at this moment; the test's take their place.
    await session.execute(
        text("DELETE FROM procrastinate_events WHERE job_id = :job"), {"job": job_id}
    )
    for kind, ago in (events or {}).items():
        await event(session, job_id, kind, ago)
    return job_id


async def event(session: AsyncSession, job_id: int, kind: str, ago: timedelta) -> None:
    await session.execute(
        text(
            "INSERT INTO procrastinate_events (job_id, type, at) "
            "VALUES (:job, CAST(:kind AS procrastinate_job_event_type), :at)"
        ),
        {"job": job_id, "kind": kind, "at": datetime.now(UTC) - ago},
    )


@pytest.mark.parametrize(
    ("name", "program"),
    [
        ("lawc api", "api"),
        ("lawc-readyz", "api"),
        ("lawc worker", "worker"),
        ("lawc backfill", "backfills and other runs"),
        ("lawc compare", "backfills and other runs"),
        ("psql", "other"),
        ("", "other"),
        (None, "other"),
    ],
)
def test_a_connection_belongs_to_a_program(name: str | None, program: str) -> None:
    assert program_of(name) == program


async def test_connections_are_counted_by_program(
    sessions: Sessions, figures: SourceFigures, fresh_database_url: str
) -> None:
    conninfo = conninfo_from_url(fresh_database_url)
    async with await psycopg.AsyncConnection.connect(conninfo, application_name="lawc backfill"):
        shown = await read(sessions, figures)
    assert shown["lawc_db_connections"] == {
        ("api",): 0,
        ("worker",): 0,
        ("backfills and other runs",): 1,
        ("other",): 1,  # the reading's own, without a name in a test
    }
    assert shown["lawc_db_connections_max"][()] >= 10


async def test_the_size_of_the_database_and_what_fills_it(
    sessions: Sessions, figures: SourceFigures
) -> None:
    shown = await read(sessions, figures)
    parts = shown["lawc_db_part_bytes"]
    assert len(parts) == BIGGEST + 1
    assert (REST,) in parts
    # The catalogue and the free space map are in the size, not in a table of ours.
    assert 0 < sum(parts.values()) <= shown["lawc_db_size_bytes"][()]


async def test_the_work_of_the_database(sessions: Sessions, figures: SourceFigures) -> None:
    shown = await read(sessions, figures)
    assert set(shown["lawc_db_transactions_total"]) == {("committed",), ("rolled back",)}
    assert set(shown["lawc_db_blocks_total"]) == {("memory",), ("disk",)}
    assert shown["lawc_db_longest_query_seconds"][()] == 0  # its own query does not count


async def test_the_longest_query_is_one_that_runs(
    sessions: Sessions, figures: SourceFigures, fresh_database_url: str
) -> None:
    conninfo = conninfo_from_url(fresh_database_url)
    async with await psycopg.AsyncConnection.connect(conninfo, autocommit=True) as other:
        query = asyncio.create_task(other.execute("SELECT pg_sleep(20)"))
        async with asyncio.timeout(10):
            while not (await read(sessions, figures))["lawc_db_longest_query_seconds"][()] > 0.2:
                await asyncio.sleep(0.05)
        await other.cancel_safe()
        with pytest.raises(psycopg.errors.QueryCanceled):
            await query


async def test_a_session_that_waits_for_a_lock_is_counted(
    sessions: Sessions, figures: SourceFigures, fresh_database_url: str
) -> None:
    conninfo = conninfo_from_url(fresh_database_url)
    lock = "SELECT pg_advisory_xact_lock(4711)"
    async with (
        await psycopg.AsyncConnection.connect(conninfo) as holder,
        await psycopg.AsyncConnection.connect(conninfo, autocommit=True) as waiter,
    ):
        await holder.execute(lock)
        assert (await read(sessions, figures))["lawc_db_waiting_for_lock"][()] == 0
        await waiter.execute("SET statement_timeout = '20s'")
        async with waiter.pipeline():  # sent, and not waited for
            await waiter.execute(lock)
            for _ in range(100):
                shown = await read(sessions, figures)
                if shown["lawc_db_waiting_for_lock"][()]:
                    break
            await holder.rollback()
    assert shown["lawc_db_waiting_for_lock"][()] == 1


async def test_the_jobs_of_each_queue_now(sessions: Sessions, figures: SourceFigures) -> None:
    async with sessions.begin() as session:
        await job(session, "runs", "doing", events={"started": timedelta(minutes=2)})
        await job(session, "webhooks", "todo", events={"deferred": timedelta(seconds=90)})
        await job(session, "webhooks", "todo", due=timedelta(seconds=40))
        await job(session, "webhooks", "todo", due=timedelta(hours=-1))
    shown = await read(sessions, figures)
    jobs = shown["lawc_jobs"]
    assert jobs["collecting", "running"] == 1
    assert jobs["collecting", "due"] == 0
    assert jobs["webhooks", "due"] == 2
    assert jobs["webhooks", "later"] == 1
    waits = shown["lawc_jobs_longest_wait_seconds"]
    assert waits["webhooks",] == pytest.approx(90, abs=20)
    assert waits["collecting",] == 0


async def test_the_jobs_of_a_day_and_how_long_they_took(
    sessions: Sessions, figures: SourceFigures
) -> None:
    async with sessions.begin() as session:
        for minutes in (1, 2, 9):
            ended = timedelta(hours=1)
            started = ended + timedelta(minutes=minutes)
            events = {"started": started, "succeeded": ended}
            await job(session, "runs", "succeeded", events=events)
        events = {"started": timedelta(hours=3), "failed": timedelta(hours=2)}
        await job(session, "webhooks", "failed", events=events)
        events = {"started": timedelta(minutes=50), "aborted": timedelta(minutes=30)}
        await job(session, "healer", "aborted", events=events)
    shown = await read(sessions, figures)
    day = shown["lawc_jobs_day"]
    assert day["collecting", "finished"] == 3
    assert day["collecting", "failed"] == 0
    assert day["webhooks", "failed"] == 1
    assert day["repair", "cut short"] == 1
    assert day["repair", "finished"] == day["repair", "failed"] == 0
    took = shown["lawc_jobs_day_seconds"]
    assert took["collecting", "half"] == pytest.approx(120, abs=1)
    assert took["collecting", "longest"] == pytest.approx(540, abs=1)
    assert took["repair", "longest"] == pytest.approx(1200, abs=1)
    # Where nothing ended there is no time, which is not 0 seconds.
    assert {queue for queue, _ in took} == {"collecting", "webhooks", "repair"}


async def test_the_time_of_a_job_is_that_of_its_last_try(
    sessions: Sessions, figures: SourceFigures
) -> None:
    async with sessions.begin() as session:
        events = {"started": timedelta(hours=5), "succeeded": timedelta(hours=1)}
        first = await job(session, "runs", "succeeded", events=events)
        await event(session, first, "started", timedelta(hours=1, minutes=3))
    took = (await read(sessions, figures))["lawc_jobs_day_seconds"]
    assert took["collecting", "longest"] == pytest.approx(180, abs=1)


async def test_a_job_planned_for_a_time_long_past_hides_nothing(
    sessions: Sessions, figures: SourceFigures
) -> None:
    """Its `scheduled` event has that time, and a later id than what ended today."""
    async with sessions.begin() as session:
        events = {"started": timedelta(hours=2), "succeeded": timedelta(hours=1)}
        await job(session, "runs", "succeeded", events=events)
        await job(session, "runs", "todo", events={"scheduled": timedelta(days=3)})
    assert (await read(sessions, figures))["lawc_jobs_day"]["collecting", "finished"] == 1


async def test_a_job_that_ended_before_the_day_does_not_count(
    sessions: Sessions, figures: SourceFigures
) -> None:
    async with sessions.begin() as session:
        events = {"started": timedelta(hours=26), "succeeded": timedelta(hours=25)}
        await job(session, "runs", "succeeded", events=events)
    assert (await read(sessions, figures))["lawc_jobs_day"]["collecting", "finished"] == 0
    async with sessions.begin() as session:  # and it does not hide one within it
        events = {"started": timedelta(hours=2), "succeeded": timedelta(hours=1)}
        await job(session, "runs", "succeeded", events=events)
    assert (await read(sessions, figures))["lawc_jobs_day"]["collecting", "finished"] == 1


async def test_requests_to_a_portal_come_from_the_last_whole_five_minutes(
    sessions: Sessions, figures: SourceFigures
) -> None:
    now = datetime(2026, 12, 29, 12, 3, tzinfo=UTC)
    async with sessions.begin() as session:
        for minute, rate, requests in ((0, 48, 500), (-5, 48, 100), (-5, 30, 50), (-10, 48, 900)):
            at = datetime(2026, 12, 29, 12, 0, tzinfo=UTC) + timedelta(minutes=minute)
            session.add(FetchSlot(host=EU, started_at=at, rate_per_minute=rate, requests=requests))
    assert (await read(sessions, figures, now))["lawc_fetch_host_per_minute"] == {(EU,): 30}
    later = now + timedelta(hours=1)
    assert (await read(sessions, figures, later))["lawc_fetch_host_per_minute"] == {(EU,): 0}


async def test_a_reading_that_fails_leaves_the_one_before(
    sessions: Sessions, figures: SourceFigures
) -> None:
    before = await read(sessions, figures)
    async with sessions.begin() as session:
        await session.execute(text("ALTER TABLE fetch_slot RENAME TO fetch_slot_away"))
    with pytest.raises(Exception, match="fetch_slot"):
        await read(sessions, figures)
    assert shown_by(figures) == before
    assert before["lawc_machine_read_timestamp_seconds"][()] > 0


async def test_every_metric_has_a_value(sessions: Sessions, figures: SourceFigures) -> None:
    shown = await read(sessions, figures)
    # Without a job that ended there is no time that one took.
    assert {name for name in READ if not shown[name]} == {"lawc_jobs_day_seconds"}


def test_every_queue_has_a_name_and_its_number_at_once(figures: SourceFigures) -> None:
    served = {queue for options in queue_workers(Settings()) for queue in options["queues"]}
    assert served == set(QUEUES)


async def test_every_connection_takes_the_name(
    fresh_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Those of the pool of the runs, and those of the job queue."""
    monkeypatch.setenv("PGAPPNAME", "lawc worker")
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    async with engine.connect() as connection:
        assert await connection.scalar(text("SHOW application_name")) == "lawc worker"
    await engine.dispose()
    connector = PsycopgConnector(conninfo=conninfo_from_url(fresh_database_url))
    async with App(connector=connector).open_async():
        shown = await connector.execute_query_one_async("SHOW application_name")
    assert shown == {"application_name": "lawc worker"}


def test_a_command_sets_the_name_of_its_connections() -> None:
    code = (
        "import asyncio, os; from lawc import cli; "
        "cli._dispatch = lambda args: asyncio.sleep(0, 0); "
        "cli.main(['worker']); print(os.environ['PGAPPNAME'])"
    )
    done = subprocess.run(  # noqa: S603  (this interpreter and a literal)
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=60
    )
    assert done.stdout.strip() == "lawc worker"

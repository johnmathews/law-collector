"""The worker waits for the queue schema instead of crash-looping before `make migrate`.

`make up` starts the worker on a fresh volume before anyone has run the migrations.
It serves /metrics (so the healthcheck passes) and waits for procrastinate's tables.
"""

import asyncio
import contextlib
import logging
import uuid
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from prometheus_client import CollectorRegistry
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from lawc.collectors.registry import Registry
from lawc.config import Settings
from lawc.db.models import Run, Source
from lawc.healer.incidents import (
    INCIDENT_METRICS,
    IncidentMetrics,
    IncidentRecord,
    IncidentState,
    IncidentTracker,
    InMemoryIncidentStore,
    SqlIncidentStore,
)
from lawc.runs import worker as worker_module
from lawc.runs.jobs import conninfo_from_url
from lawc.runs.worker import QueueSchemaMissingError, wait_for_queue_schema


async def test_a_migrated_database_is_ready_at_once(fresh_database_url: str) -> None:
    await wait_for_queue_schema(conninfo_from_url(fresh_database_url), timeout=1)


async def test_an_unmigrated_database_times_out(empty_database_url: str) -> None:
    with pytest.raises(QueueSchemaMissingError, match="make migrate"):
        await wait_for_queue_schema(
            conninfo_from_url(empty_database_url), interval=0.05, timeout=0.2
        )


async def test_an_unreachable_database_is_waited_for_too() -> None:
    with pytest.raises(QueueSchemaMissingError, match="unreachable"):
        await wait_for_queue_schema(
            "postgresql://nobody:x@127.0.0.1:1/none?connect_timeout=1", interval=0.05, timeout=0.2
        )


async def test_the_wait_ends_when_the_migrations_land(
    empty_database_url: str, make_alembic_config: Callable[[str], Config]
) -> None:
    waiting = asyncio.create_task(
        wait_for_queue_schema(conninfo_from_url(empty_database_url), interval=0.05, timeout=30)
    )
    await asyncio.sleep(0.2)
    assert not waiting.done()
    await asyncio.to_thread(command.upgrade, make_alembic_config(empty_database_url), "head")
    await asyncio.wait_for(waiting, timeout=10)


# --- W12: the incident gauge at start ------------------------------------------------ #


class _NoWorkers:
    """Stands in for the procrastinate app: it opens, and runs no worker."""

    @contextlib.asynccontextmanager
    async def open_async(self) -> AsyncIterator["_NoWorkers"]:
        yield self

    async def run_worker_async(self, **options: Any) -> None:
        return None


async def test_the_worker_sets_the_incident_gauge_after_the_schema_wait(
    fresh_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A restarted worker shows every incident the table holds, not an empty gauge.
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    source_key = f"gauge_{uuid.uuid4().hex[:8]}"  # this process's gauge is shared
    try:
        async with sessions.begin() as session:
            source = Source(key=source_key, name="Gauge", jurisdiction="XX")
            session.add(source)
            await session.flush()
            run = Run(source_id=source.id)
            session.add(run)
            await session.flush()
            run_id = run.id
        now = datetime.now(UTC)
        await SqlIncidentStore(sessions).create(
            IncidentRecord(
                key="20261215-0a0b0c",
                source_key=source_key,
                state=IncidentState.UNHEALED,
                run_id=run_id,
                last_run_id=run_id,
                reason="quarantined",
                opened_at=now,
                updated_at=now,
            )
        )
    finally:
        await engine.dispose()
    order: list[str] = []

    async def schema_ready(conninfo: str) -> None:
        order.append("schema")

    refresh = worker_module.refresh_incident_metrics
    sweep = worker_module.sweep_lost_sessions

    async def refreshed(tracker: IncidentTracker) -> None:
        order.append("gauge")
        await refresh(tracker)

    async def swept(tracker: IncidentTracker) -> None:
        order.append("sweep")
        await sweep(tracker)

    monkeypatch.setattr(worker_module, "create_app", lambda **kwargs: _NoWorkers())
    monkeypatch.setattr(worker_module, "wait_for_queue_schema", schema_ready)
    monkeypatch.setattr(worker_module, "refresh_incident_metrics", refreshed)
    monkeypatch.setattr(worker_module, "sweep_lost_sessions", swept)
    settings = Settings(
        _env_file=None, env="local", database_url=fresh_database_url, metrics_port=0
    )
    await worker_module.run_worker(settings, Registry([]), wait=False)

    assert order == ["schema", "sweep", "gauge"]
    assert INCIDENT_METRICS.value(source_key, IncidentState.UNHEALED) == 1
    assert INCIDENT_METRICS.value(source_key, IncidentState.OPEN) == 0


async def _incident_investigating_since(
    database_url: str, ago: timedelta
) -> tuple[async_sessionmaker[AsyncSession], AsyncEngine, str]:
    engine = create_async_engine(database_url, poolclass=NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    source_key = f"lost_{uuid.uuid4().hex[:8]}"  # this process's gauge is shared
    async with sessions.begin() as session:
        source = Source(key=source_key, name="Lost", jurisdiction="XX")
        session.add(source)
        await session.flush()
        run = Run(source_id=source.id)
        session.add(run)
        await session.flush()
        run_id = run.id
    started = datetime.now(UTC) - ago
    await SqlIncidentStore(sessions).create(
        IncidentRecord(
            key=f"20261215-{uuid.uuid4().hex[:6]}",
            source_key=source_key,
            state=IncidentState.INVESTIGATING,
            run_id=run_id,
            last_run_id=run_id,
            reason="quarantined",
            opened_at=started,
            updated_at=started,
            attempts=1,
            investigating_since=started,
        )
    )
    return sessions, engine, source_key


@pytest.mark.parametrize(
    ("ago", "after"), [(timedelta(hours=2), "unhealed"), (timedelta(minutes=5), "investigating")]
)
async def test_the_worker_sweeps_a_session_lost_in_the_last_deploy_at_start(
    fresh_database_url: str, monkeypatch: pytest.MonkeyPatch, ago: timedelta, after: str
) -> None:
    # A deploy killed the worker mid-session: the new worker moves the incident to
    # `unhealed` ("session lost") before it takes jobs. A live one (recent) is untouched.
    sessions, engine, source_key = await _incident_investigating_since(fresh_database_url, ago)
    try:

        async def schema_ready(conninfo: str) -> None:
            return None

        monkeypatch.setattr(worker_module, "create_app", lambda **kwargs: _NoWorkers())
        monkeypatch.setattr(worker_module, "wait_for_queue_schema", schema_ready)
        settings = Settings(
            _env_file=None, env="local", database_url=fresh_database_url, metrics_port=0
        )
        await worker_module.run_worker(settings, Registry([]), wait=False)

        stored = await SqlIncidentStore(sessions).active_for(source_key)
        assert stored is not None
        assert stored.state.value == after
        assert INCIDENT_METRICS.value(source_key, stored.state) == 1
        if after == "unhealed":
            assert stored.detail is not None and stored.detail.startswith("session lost")
            assert INCIDENT_METRICS.investigating_since(source_key) == 0
        else:
            assert INCIDENT_METRICS.investigating_since(source_key) > 0
    finally:
        await engine.dispose()


async def test_a_sweep_that_fails_does_not_stop_the_worker(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Broken(InMemoryIncidentStore):
        async def investigating(self) -> list[IncidentRecord]:
            msg = "relation incident does not exist"
            raise RuntimeError(msg)

    tracker = IncidentTracker(Broken(), metrics=IncidentMetrics(CollectorRegistry()))
    with caplog.at_level(logging.WARNING, logger="lawc.worker"):
        await worker_module.sweep_lost_sessions(tracker)
    assert "lost sessions not swept" in caplog.text


async def test_a_gauge_that_cannot_be_read_does_not_stop_the_worker(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Broken(InMemoryIncidentStore):
        async def counts(self) -> dict[tuple[str, IncidentState], int]:
            msg = "relation incident does not exist"
            raise RuntimeError(msg)

    tracker = IncidentTracker(Broken(), metrics=IncidentMetrics(CollectorRegistry()))
    with caplog.at_level(logging.WARNING, logger="lawc.worker"):
        await worker_module.refresh_incident_metrics(tracker)
    assert "incident gauge not refreshed" in caplog.text

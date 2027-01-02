"""The worker waits for the queue schema instead of crash-looping before `make migrate`.

`make up` starts the worker on a fresh volume before anyone has run the migrations.
It serves /metrics (so the healthcheck passes) and waits for procrastinate's tables.
"""

import asyncio
import contextlib
import inspect
import logging
import shutil
import time
import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from alembic import command
from alembic.config import Config
from procrastinate.jobs import Status
from prometheus_client import REGISTRY, CollectorRegistry
from pydantic import SecretStr
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from lawc.collectors.registry import RegisteredSource, Registry, load_source_package
from lawc.config import Settings
from lawc.db.models import Run, RunStatus, RunVerdict, Source
from lawc.db.models.fetch import FetchHost
from lawc.db.models.healer import AgentSession, SessionEnd
from lawc.fetch import HostPolicy
from lawc.healer.budget import HEALER_METRICS, month_start
from lawc.healer.incidents import (
    INCIDENT_METRICS,
    IncidentMetrics,
    IncidentRecord,
    IncidentState,
    IncidentTracker,
    InMemoryIncidentStore,
    SqlIncidentStore,
)
from lawc.health.metrics import LAST_GOOD, restore_verdicts
from lawc.runs import worker as worker_module
from lawc.runs.jobs import STALLED_TASK, conninfo_from_url, create_app
from lawc.runs.rates_metrics import KEY_END, PORTALS_READ
from lawc.runs.source_metrics import COUNT_TIMEOUT_MS, DOCUMENT_COUNTS
from lawc.runs.worker import QueueSchemaMissingError, queue_workers, wait_for_queue_schema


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

    async def restored(*args: Any) -> None:
        order.append("last_good")

    async def verdicts(*args: Any) -> None:
        order.append("verdict")

    async def recovered(*args: Any) -> None:
        order.append("stalled")

    monkeypatch.setattr(worker_module, "create_app", lambda **kwargs: _NoWorkers())
    monkeypatch.setattr(worker_module, "wait_for_queue_schema", schema_ready)
    monkeypatch.setattr(worker_module, "refresh_incident_metrics", refreshed)
    monkeypatch.setattr(worker_module, "sweep_lost_sessions", swept)
    monkeypatch.setattr(worker_module, "restore_last_good_gauges", restored)
    monkeypatch.setattr(worker_module, "restore_verdict_gauges", verdicts)
    monkeypatch.setattr(worker_module, "recover_stalled_jobs_at_start", recovered)
    settings = Settings(
        _env_file=None, env="local", database_url=fresh_database_url, metrics_port=0
    )
    await worker_module.run_worker(settings, Registry([]), wait=False)

    assert order == ["schema", "sweep", "gauge", "last_good", "verdict", "stalled"]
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


async def test_the_worker_knows_at_its_start_that_the_months_money_is_spent(
    fresh_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every deploy starts a new worker. If it said "not spent" until the next session, it
    would end a firing alert; and a session its predecessor lost would stay `running`."""
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    row: dict[str, Any] = {
        "source_key": "nl_bwb",
        "model": "m",
        "month": month_start(now),
        "monthly_cap_usd": 50,
        "session_cap_usd": 5,
        "reserved_usd": 5,
    }
    lost = now - timedelta(hours=2)
    try:
        async with sessions() as session, session.begin():
            settled = {"status": "finished", "started_at": now, "finished_at": now}
            session.add(AgentSession(session_key="dear", spent_usd=48, **settled, **row))
            session.add(AgentSession(session_key="lost", started_at=lost, **row))

        async def schema_ready(conninfo: str) -> None:
            return None

        monkeypatch.setattr(worker_module, "create_app", lambda **kwargs: _NoWorkers())
        monkeypatch.setattr(worker_module, "wait_for_queue_schema", schema_ready)
        HEALER_METRICS.budget_exhausted.set(0)
        settings = Settings(
            _env_file=None, env="local", database_url=fresh_database_url, metrics_port=0
        )
        await worker_module.run_worker(settings, Registry([]), wait=False)

        assert REGISTRY.get_sample_value("lawc_healer_agent_budget_exhausted") == 1
        async with sessions() as session:
            found = await session.scalar(
                select(AgentSession).where(AgentSession.session_key == "lost")
            )
        assert found is not None
        assert found.status.value == "failed"
        assert found.spent_usd == 5
        assert found.spent_is_cap
        assert found.ended is SessionEnd.STOPPED
    finally:
        HEALER_METRICS.budget_exhausted.set(0)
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


# --- W18: the last-good gauge at start --------------------------------------------- #


def _toy_copy(toy_dir: Path, target: Path, key: str, *, enabled: bool) -> RegisteredSource:
    """The toy source under another key, enabled or not."""
    shutil.copytree(toy_dir, target, ignore=shutil.ignore_patterns("__pycache__"))
    toml = target / "source.toml"
    text = toml.read_text(encoding="utf-8").replace('key = "toy_source"', f'key = "{key}"')
    if enabled:
        text = text.replace("enabled = false", "enabled = true")
    toml.write_text(text, encoding="utf-8")
    return load_source_package(target)


async def _published_run(
    database_url: str,
    key: str,
    finished_at: datetime,
    verdict: RunVerdict = RunVerdict.PUBLISHABLE,
) -> None:
    engine = create_async_engine(database_url, poolclass=NullPool)
    try:
        async with async_sessionmaker(engine).begin() as session:
            source = Source(key=key, name=key, jurisdiction="XX")
            session.add(source)
            await session.flush()
            session.add(
                Run(
                    source_id=source.id,
                    status=RunStatus.SUCCEEDED,
                    verdict=verdict,
                    started_at=finished_at - timedelta(minutes=10),
                    finished_at=finished_at,
                )
            )
    finally:
        await engine.dispose()


async def test_the_worker_restores_the_last_good_gauge_of_its_enabled_sources(
    fresh_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    toy: RegisteredSource,
) -> None:
    # The stale alert (36 h since the last good run) reads this gauge. Without it, a
    # restarted worker shows nothing until a source is judged again, so a source that
    # never runs again after a restart would never alert.
    key = f"lastgood_{uuid.uuid4().hex[:8]}"  # this process's gauge is shared
    enabled = _toy_copy(toy.path, tmp_path / key, key, enabled=True)
    off = _toy_copy(toy.path, tmp_path / f"{key}_off", f"{key}_off", enabled=False)
    finished = datetime(2026, 12, 14, 4, 40, 7, tzinfo=UTC)
    await _published_run(fresh_database_url, key, finished)
    await _published_run(fresh_database_url, f"{key}_off", finished)

    async def schema_ready(conninfo: str) -> None:
        return None

    monkeypatch.setattr(worker_module, "create_app", lambda **kwargs: _NoWorkers())
    monkeypatch.setattr(worker_module, "wait_for_queue_schema", schema_ready)
    settings = Settings(
        _env_file=None, env="local", database_url=fresh_database_url, metrics_port=0
    )
    await worker_module.run_worker(settings, Registry([enabled, off]), wait=False)

    assert REGISTRY.get_sample_value(LAST_GOOD, {"source": key}) == finished.timestamp()
    # A disabled source is not scheduled: a gauge for it would only grow stale and alert.
    assert REGISTRY.get_sample_value(LAST_GOOD, {"source": f"{key}_off"}) is None


@pytest.mark.parametrize("read", [False, True], ids=["hidden", "its copies are read"])
async def test_a_source_that_only_keeps_copies_has_no_gauge_about_published_runs(
    read: bool,
    fresh_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    toy: RegisteredSource,
) -> None:
    """It published once, and was switched to copies: the age of that run and its verdict would
    raise "source stale" and "run held" for as long as it only keeps copies."""
    key = f"copied_{uuid.uuid4().hex[:8]}"  # this process's gauges are shared
    made = _toy_copy(toy.path, tmp_path / key, key, enabled=True)
    changes = {"collect_only": True, "read_copies": read}
    copied = replace(made, config=made.config.model_copy(update=changes))
    finished = datetime(2026, 12, 14, 4, 40, 7, tzinfo=UTC)
    await _published_run(fresh_database_url, key, finished)

    async def schema_ready(conninfo: str) -> None:
        return None

    monkeypatch.setattr(worker_module, "create_app", lambda **kwargs: _NoWorkers())
    monkeypatch.setattr(worker_module, "wait_for_queue_schema", schema_ready)
    settings = Settings(
        _env_file=None, env="local", database_url=fresh_database_url, metrics_port=0
    )
    await worker_module.run_worker(settings, Registry([copied]), wait=False)

    assert REGISTRY.get_sample_value(LAST_GOOD, {"source": key}) is None
    labels = {"source": key, "verdict": RunVerdict.PUBLISHABLE.value}
    assert REGISTRY.get_sample_value(VERDICT, labels) is None


PRODUCTION = {
    "s3_access_key_id": "GKprod",
    "s3_secret_access_key": "prod-secret",
    "web_client_ip_header": "CF-Connecting-IP",
}


@pytest.mark.parametrize(
    ("env", "own", "scheduled"), [("local", {}, []), ("production", PRODUCTION, ["on"])]
)
async def test_a_local_worker_puts_no_source_on_its_schedule(
    env: Any,
    own: dict[str, Any],
    scheduled: list[str],
    fresh_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
    toy: RegisteredSource,
) -> None:
    # A local stack and the server share an internet address and not their pace, so a portal
    # would see both. `lawc run` by hand still works.
    source = _toy_copy(toy.path, tmp_path / "on", "on", enabled=True)
    apps = []

    async def schema_ready(conninfo: str) -> None:
        return None

    def build(**kwargs: Any) -> _NoWorkers:
        apps.append(create_app(**kwargs))
        return _NoWorkers()

    monkeypatch.setattr(worker_module, "create_app", build)
    monkeypatch.setattr(worker_module, "wait_for_queue_schema", schema_ready)
    settings = Settings(
        _env_file=None, env=env, database_url=fresh_database_url, metrics_port=0, **own
    )
    with caplog.at_level(logging.INFO, logger="lawc.worker"):
        await worker_module.run_worker(settings, Registry([source]), wait=False)

    periodic = [name for _, name in apps[0].periodic_registry.periodic_tasks]
    assert [name for name in periodic if name == "on"] == scheduled
    assert "stalled-jobs" in periodic
    [started] = [r for r in caplog.records if r.getMessage() == "worker started"]
    assert vars(started)["scheduled"] == scheduled
    said = [r for r in caplog.records if "no source is scheduled" in r.getMessage()]
    assert len(said) == (env == "local")


async def test_a_last_good_gauge_that_cannot_be_read_does_not_stop_the_worker(
    caplog: pytest.LogCaptureFixture, empty_database_url: str
) -> None:
    engine = create_async_engine(empty_database_url, poolclass=NullPool)
    try:
        with caplog.at_level(logging.WARNING, logger="lawc.worker"):
            await worker_module.restore_last_good_gauges(async_sessionmaker(engine), ["toy"])
    finally:
        await engine.dispose()
    assert "last-good gauge not restored" in caplog.text


# --- W42: the verdict gauge at start ------------------------------------------------- #

VERDICT = "lawc_health_run_verdict"


async def test_the_worker_restores_the_verdict_gauge_of_its_enabled_sources(
    fresh_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    toy: RegisteredSource,
) -> None:
    # The quarantine, held and blocked alerts read this gauge. Without it a roll makes
    # a firing alert's series vanish, and Grafana resolves it (noData OK) for a day.
    key = f"verdict_{uuid.uuid4().hex[:8]}"  # this process's gauge is shared
    enabled = _toy_copy(toy.path, tmp_path / key, key, enabled=True)
    off = _toy_copy(toy.path, tmp_path / f"{key}_off", f"{key}_off", enabled=False)
    finished = datetime(2026, 12, 14, 4, 40, 7, tzinfo=UTC)
    await _published_run(fresh_database_url, key, finished, RunVerdict.QUARANTINED)
    await _published_run(fresh_database_url, f"{key}_off", finished, RunVerdict.QUARANTINED)

    async def schema_ready(conninfo: str) -> None:
        return None

    monkeypatch.setattr(worker_module, "create_app", lambda **kwargs: _NoWorkers())
    monkeypatch.setattr(worker_module, "wait_for_queue_schema", schema_ready)
    settings = Settings(
        _env_file=None, env="local", database_url=fresh_database_url, metrics_port=0
    )
    await worker_module.run_worker(settings, Registry([enabled, off]), wait=False)

    labels = {"source": key, "verdict": RunVerdict.QUARANTINED.value}
    assert REGISTRY.get_sample_value(VERDICT, labels) == 1
    labels = {"source": key, "verdict": RunVerdict.PUBLISHABLE.value}
    assert REGISTRY.get_sample_value(VERDICT, labels) == 0
    # A disabled source is not scheduled: its old verdict would alert with nothing to fix.
    labels = {"source": f"{key}_off", "verdict": RunVerdict.QUARANTINED.value}
    assert REGISTRY.get_sample_value(VERDICT, labels) is None


# --- W65: a release in another process ------------------------------------------------ #


async def test_the_worker_sees_a_run_that_another_process_released(
    fresh_database_url: str,
) -> None:
    """`lawc release` runs in its own process, so only the database tells the worker."""
    key = f"released_{uuid.uuid4().hex[:8]}"  # this process's gauge is shared
    finished = datetime(2026, 12, 29, 5, 30, 42, tzinfo=UTC)
    await _published_run(fresh_database_url, key, finished, RunVerdict.HELD)
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    sessions = async_sessionmaker(engine)

    def shown(verdict: RunVerdict) -> float | None:
        return REGISTRY.get_sample_value(VERDICT, {"source": key, "verdict": verdict.value})

    try:
        await worker_module.restore_verdict_gauges(sessions, [key])
        assert shown(RunVerdict.HELD) == 1
        assert REGISTRY.get_sample_value(LAST_GOOD, {"source": key}) is None
        async with worker_module.health_shown(sessions, [key], every=0.02):
            async with sessions.begin() as session:
                await session.execute(update(Run).values(verdict=RunVerdict.PUBLISHABLE))
            async with asyncio.timeout(10):
                while shown(RunVerdict.PUBLISHABLE) != 1:
                    await asyncio.sleep(0.01)
                while REGISTRY.get_sample_value(LAST_GOOD, {"source": key}) is None:
                    await asyncio.sleep(0.01)
        assert shown(RunVerdict.HELD) == 0
        assert REGISTRY.get_sample_value(LAST_GOOD, {"source": key}) == finished.timestamp()
    finally:
        await engine.dispose()


async def test_the_worker_keeps_rereading_the_verdicts_while_it_runs(
    fresh_database_url: str, monkeypatch: pytest.MonkeyPatch, toy: RegisteredSource, tmp_path: Path
) -> None:
    key = f"reread_{uuid.uuid4().hex[:8]}"
    enabled = _toy_copy(toy.path, tmp_path / key, key, enabled=True)
    off = _toy_copy(toy.path, tmp_path / f"{key}_off", f"{key}_off", enabled=False)
    usual = inspect.signature(worker_module.health_shown).parameters["every"].default
    asked: list[tuple[list[str], float]] = []
    rereading = False
    while_at_work: list[bool] = []

    @contextlib.asynccontextmanager
    async def watched(
        sessions: object, sources: list[str], every: float = usual
    ) -> AsyncIterator[None]:
        nonlocal rereading
        asked.append((list(sources), every))
        rereading = True
        yield
        rereading = False

    class AtWork(_NoWorkers):
        async def run_worker_async(self, **options: Any) -> None:
            while_at_work.append(rereading)

    async def schema_ready(conninfo: str) -> None:
        return None

    monkeypatch.setattr(worker_module, "create_app", lambda **kwargs: AtWork())
    monkeypatch.setattr(worker_module, "wait_for_queue_schema", schema_ready)
    monkeypatch.setattr(worker_module, "health_shown", watched)
    settings = Settings(
        _env_file=None, env="local", database_url=fresh_database_url, metrics_port=0
    )
    await worker_module.run_worker(settings, Registry([enabled, off]), wait=False)
    [(sources, every)] = asked
    assert sources == [key]
    assert every <= 30, "a release is seen within a minute"
    assert while_at_work and all(while_at_work)


async def test_each_outage_is_logged_when_it_starts_and_when_it_ends(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    passes = [False, False, True, True, False, False, True]
    answers = iter([ok for ok in passes for _ in ("last good runs", "verdicts")])

    async def reading(*_: object) -> None:
        if not next(answers):
            raise ConnectionError("away")

    monkeypatch.setattr(worker_module, "restore_verdicts", reading)
    monkeypatch.setattr(worker_module, "restore_last_good", reading)
    failing: set[str] = set()
    with caplog.at_level(logging.INFO, logger="lawc.worker"):
        for _ in passes:
            await worker_module.show_health(async_sessionmaker(), [], None, failing)
    said = [record.getMessage() for record in caplog.records if "verdicts" in record.getMessage()]
    starts, ends = "the verdicts not read: ConnectionError: away", "the verdicts are read again"
    assert said == [starts, ends, starts, ends]


@pytest.mark.parametrize("hangs", [False, True])
async def test_verdicts_that_cannot_be_reread_keep_their_values(
    caplog: pytest.LogCaptureFixture,
    fresh_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    hangs: bool,
) -> None:
    key = f"kept_{uuid.uuid4().hex[:8]}"
    await _published_run(
        fresh_database_url, key, datetime(2026, 12, 29, 5, 30, tzinfo=UTC), RunVerdict.HELD
    )
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    sessions = async_sessionmaker(engine)

    async def broken(*_: object) -> None:
        if hangs:
            await asyncio.sleep(3600)
        raise ValueError("a mistake")

    try:
        await worker_module.restore_verdict_gauges(sessions, [key])
        monkeypatch.setattr(worker_module, "restore_verdicts", broken)
        monkeypatch.setattr(worker_module, "PORTALS_READ_SECONDS", 0.05)
        async with asyncio.timeout(20):
            await worker_module.show_health(sessions, [key])
    finally:
        await engine.dispose()
    labels = {"source": key, "verdict": RunVerdict.HELD.value}
    assert REGISTRY.get_sample_value(VERDICT, labels) == 1
    assert ("TimeoutError" if hangs else "a mistake") in caplog.text


async def test_a_silent_database_neither_floods_the_log_nor_holds_up_the_worker(
    caplog: pytest.LogCaptureFixture, fresh_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Readings that no cancel can end: they do not pile up, one line says that they fail, the
    worker stops at once, and a reading that works again is shown."""
    key = f"silent_{uuid.uuid4().hex[:8]}"
    await _published_run(
        fresh_database_url, key, datetime(2026, 12, 29, 5, 30, tzinfo=UTC), RunVerdict.HELD
    )
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    sessions = async_sessionmaker(engine)
    restore, silent, started = restore_verdicts, asyncio.Event(), 0
    readings: set[asyncio.Task[object]] = set()
    silent.set()

    async def deaf(*args: Any) -> object:
        nonlocal started
        started += 1
        if task := asyncio.current_task():
            readings.add(task)
        while silent.is_set():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.sleep(0.02)
        return await restore(*args)

    monkeypatch.setattr(worker_module, "restore_verdicts", deaf)
    monkeypatch.setattr(worker_module, "PORTALS_READ_SECONDS", 0.05)
    labels = {"source": key, "verdict": RunVerdict.HELD.value}
    warning, again = "the verdicts not read", "the verdicts are read again"
    try:
        with caplog.at_level(logging.INFO, logger="lawc.worker"):
            async with asyncio.timeout(20):
                async with worker_module.health_shown(sessions, [key], every=0.01):
                    await asyncio.sleep(0.6)
                    stopping = time.monotonic()
                assert time.monotonic() - stopping < 0.5
                assert started == worker_module.PORTALS_STUCK
                assert caplog.text.count(warning) == 1

                async with worker_module.health_shown(sessions, [key], every=0.01):
                    await asyncio.sleep(0.2)
                    monkeypatch.setattr(worker_module, "PORTALS_READ_SECONDS", 10.0)
                    silent.clear()
                    while again not in caplog.text:
                        await asyncio.sleep(0.01)
        assert REGISTRY.get_sample_value(VERDICT, labels) == 1
        assert caplog.text.count(warning) == 2, "one line for each worker's outage"
    finally:
        silent.clear()
        # The readings that were left behind open their connections now. When the event loop
        # closes just as one of them finishes, its connection can stay open (#147).
        await asyncio.gather(*readings, return_exceptions=True)
        await engine.dispose()


HOST_CLOSED = "lawc_fetch_host_closed"
READ_AT = "lawc_fetch_portals_read_timestamp_seconds"


async def test_the_worker_shows_which_portals_are_closed_and_keeps_looking(
    fresh_database_url: str,
) -> None:
    host, other = f"{uuid.uuid4().hex}.example", f"{uuid.uuid4().hex}.example"
    policies = dict.fromkeys((host, other), HostPolicy(accept="*/*"))
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    sessions = async_sessionmaker(engine)

    async def sample(expected: float) -> None:
        async with asyncio.timeout(10):
            while REGISTRY.get_sample_value(HOST_CLOSED, {"portal": host}) != expected:
                await asyncio.sleep(0.01)

    try:
        async with sessions.begin() as session:
            session.add(FetchHost(host=host))
        async with worker_module.portals_shown(sessions, policies, every=0.02):
            assert REGISTRY.get_sample_value(HOST_CLOSED, {"portal": host}) == 0
            assert REGISTRY.get_sample_value(HOST_CLOSED, {"portal": other}) == 0
            closing = update(FetchHost).values(
                closed_at=datetime.now(UTC), closed_by="run 9", closed_reason="a bot check"
            )
            async with sessions.begin() as session:
                await session.execute(closing)
            await sample(1)
            opening = update(FetchHost).values(closed_at=None, closed_by=None, closed_reason=None)
            async with sessions.begin() as session:
                await session.execute(opening)
            await sample(0)
        assert REGISTRY.get_sample_value(HOST_CLOSED, {"portal": other}) == 0
    finally:
        await engine.dispose()


async def test_a_worker_that_starts_shows_the_closed_portals(
    monkeypatch: pytest.MonkeyPatch, fresh_database_url: str, toy: RegisteredSource
) -> None:
    """Without this the alert "portal closed" never fires."""
    [host] = toy.config.host_policies()
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    async with async_sessionmaker(engine).begin() as session:
        closed = {"closed_by": "run 9", "closed_reason": "a bot check"}
        session.add(FetchHost(host=host, closed_at=datetime.now(UTC), **closed))

    async def schema_ready(conninfo: str) -> None:
        return None

    monkeypatch.setattr(worker_module, "create_app", lambda **kwargs: _NoWorkers())
    monkeypatch.setattr(worker_module, "wait_for_queue_schema", schema_ready)
    settings = Settings(
        _env_file=None, env="local", database_url=fresh_database_url, metrics_port=0
    )
    await worker_module.run_worker(settings, Registry([toy]), wait=False)
    assert REGISTRY.get_sample_value(HOST_CLOSED, {"portal": host}) == 1

    async with async_sessionmaker(engine).begin() as session:  # this process's gauge is shared
        await session.execute(delete(FetchHost))
    await worker_module.run_worker(settings, Registry([toy]), wait=False)
    assert REGISTRY.get_sample_value(HOST_CLOSED, {"portal": host}) == 0
    await engine.dispose()


async def test_portals_that_cannot_be_read_do_not_stop_the_worker(
    caplog: pytest.LogCaptureFixture, empty_database_url: str
) -> None:
    engine = create_async_engine(empty_database_url, poolclass=NullPool)
    try:
        with caplog.at_level(logging.WARNING, logger="lawc.worker"):
            policies = {"a.example": HostPolicy(accept="*/*")}
            async with worker_module.portals_shown(async_sessionmaker(engine), policies):
                pass
    finally:
        await engine.dispose()
    assert "the portals' metrics not read" in caplog.text


@pytest.mark.parametrize("hangs", [False, True])
async def test_a_closed_portal_is_shown_also_when_the_other_metrics_fail_or_hang(
    caplog: pytest.LogCaptureFixture,
    fresh_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    hangs: bool,
) -> None:
    host = f"{uuid.uuid4().hex}.example"
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    sessions = async_sessionmaker(engine)

    async def broken(*_: object) -> None:
        if hangs:
            await asyncio.sleep(3600)
        raise ValueError("a mistake")

    monkeypatch.setattr(worker_module, "show_pace", broken)
    monkeypatch.setattr(worker_module, "PORTALS_READ_SECONDS", 1.0)
    try:
        async with sessions.begin() as session:
            closed = {"closed_by": "run 9", "closed_reason": "a bot check"}
            session.add(FetchHost(host=host, closed_at=datetime.now(UTC), **closed))
        async with asyncio.timeout(20):
            await worker_module.show_portals(sessions, {host: HostPolicy(accept="*/*")})
    finally:
        await engine.dispose()
    assert REGISTRY.get_sample_value(HOST_CLOSED, {"portal": host}) == 1
    assert ("TimeoutError" if hangs else "a mistake") in caplog.text


async def test_a_reading_that_cannot_be_ended_holds_up_neither_the_next_nor_the_worker(
    caplog: pytest.LogCaptureFixture, fresh_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A database that falls silent while the session closes: a cancel does not end that."""
    host = f"{uuid.uuid4().hex}.example"
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    sessions = async_sessionmaker(engine)
    let_go = asyncio.Event()
    started = 0

    async def deaf(*_: object) -> None:
        nonlocal started
        started += 1
        while not let_go.is_set():
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.sleep(0.2)

    monkeypatch.setattr(worker_module, "show_pace", deaf)
    monkeypatch.setattr(worker_module, "PORTALS_READ_SECONDS", 0.05)
    policies = {host: HostPolicy(accept="*/*")}
    read = {"what": "pace"}
    before = REGISTRY.get_sample_value(READ_AT, read)
    try:
        async with sessions.begin() as session:
            session.add(FetchHost(host=host))
        async with asyncio.timeout(20):
            async with worker_module.portals_shown(sessions, policies, every=0.05):
                try:
                    while started < worker_module.PORTALS_STUCK:  # however slow the machine is
                        await asyncio.sleep(0.05)
                    await asyncio.sleep(0.5)  # the time for some more, if nothing held them back
                    assert started == worker_module.PORTALS_STUCK, "hanging readings pile up"
                    assert REGISTRY.get_sample_value(READ_AT, read) == before
                    closed = {"closed_by": "run 9", "closed_reason": "a bot check"}
                    async with sessions.begin() as session:
                        await session.execute(
                            update(FetchHost).values(closed_at=func.now(), **closed)
                        )
                    while REGISTRY.get_sample_value(HOST_CLOSED, {"portal": host}) != 1:
                        await asyncio.sleep(0.05)
                finally:
                    let_go.set()
    finally:
        await engine.dispose()
    assert "TimeoutError" in caplog.text


async def test_a_worker_that_has_read_nothing_yet_says_so_from_its_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While Postgres is away it waits, for hours perhaps. A metric that is missing then would
    send no message."""
    seen: list[float | None] = []

    async def waiting(conninfo: str) -> None:
        seen.extend(REGISTRY.get_sample_value(READ_AT, {"what": w}) for w in ("closed", "pace"))
        raise QueueSchemaMissingError("the database is unreachable")

    for what in ("closed", "pace"):
        PORTALS_READ.labels(what).set(5)  # another test's, in this process
    monkeypatch.setattr(worker_module, "wait_for_queue_schema", waiting)
    settings = Settings(_env_file=None, env="local", metrics_port=0)
    with pytest.raises(QueueSchemaMissingError):
        await worker_module.run_worker(settings, Registry([]), wait=False)
    assert seen == [0, 0]


async def test_the_metrics_say_when_the_portals_were_read(fresh_database_url: str) -> None:
    """During an outage they keep their values, and look as good as new."""
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    before = time.time()
    try:
        await worker_module.show_portals(async_sessionmaker(engine), {})
        for what in ("closed", "pace"):
            assert (REGISTRY.get_sample_value(READ_AT, {"what": what}) or 0) >= before
    finally:
        await engine.dispose()


async def test_a_verdict_gauge_that_cannot_be_read_does_not_stop_the_worker(
    caplog: pytest.LogCaptureFixture, empty_database_url: str
) -> None:
    engine = create_async_engine(empty_database_url, poolclass=NullPool)
    try:
        with caplog.at_level(logging.WARNING, logger="lawc.worker"):
            await worker_module.restore_verdict_gauges(async_sessionmaker(engine), ["toy"])
    finally:
        await engine.dispose()
    assert "verdict gauge not restored" in caplog.text


async def test_the_worker_keeps_starting_when_the_verdict_restore_fails(
    caplog: pytest.LogCaptureFixture,
    fresh_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The restore raises: the worker logs it and still recovers jobs and runs its queues.
    reached: list[str] = []

    async def schema_ready(conninfo: str) -> None:
        return None

    async def broken(*args: Any) -> None:
        raise RuntimeError("database gone")

    async def recovered(*args: Any) -> None:
        reached.append("stalled")

    monkeypatch.setattr(worker_module, "create_app", lambda **kwargs: _NoWorkers())
    monkeypatch.setattr(worker_module, "wait_for_queue_schema", schema_ready)
    monkeypatch.setattr(worker_module, "restore_verdicts", broken)
    monkeypatch.setattr(worker_module, "recover_stalled_jobs_at_start", recovered)
    settings = Settings(
        _env_file=None, env="local", database_url=fresh_database_url, metrics_port=0
    )
    with caplog.at_level(logging.WARNING, logger="lawc.worker"):
        await worker_module.run_worker(settings, Registry([]), wait=False)
    assert "verdict gauge not restored: database gone" in caplog.text
    assert reached == ["stalled"]


# --- W18: stalled jobs at start ----------------------------------------------------- #


async def test_a_restarted_worker_recovers_a_job_its_predecessor_left_doing(
    fresh_database_url: str,
) -> None:
    # The last worker died mid-job (SIGKILL after the deploy's grace period): its job is
    # `doing` and its heartbeat old. The new worker retries it before it takes jobs, and
    # runs it. (The job here is the recovery job itself: it needs no source.)
    conninfo = conninfo_from_url(fresh_database_url)
    app = create_app(conninfo=conninfo, registry=Registry([]), environment=None)
    async with app.open_async():
        await app.tasks[STALLED_TASK].defer_async(timestamp=1_800_000_000)
        dead_worker = await app.job_manager.register_worker()
        job = await app.job_manager.fetch_job(queues=None, worker_id=dead_worker)
        assert job is not None and job.id is not None
        await app.connector.execute_query_async(
            "UPDATE procrastinate_workers SET last_heartbeat = now() - interval '1 hour'"
        )
    settings = Settings(
        _env_file=None, env="local", database_url=fresh_database_url, metrics_port=0
    )
    await worker_module.run_worker(settings, Registry([]), wait=False)

    async with app.open_async():
        assert await app.job_manager.get_job_status_async(job.id) == Status.SUCCEEDED


async def test_a_recovery_that_fails_at_start_does_not_stop_the_worker(
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings = Settings(_env_file=None, metrics_port=0)
    with caplog.at_level(logging.WARNING, logger="lawc.worker"):
        await worker_module.recover_stalled_jobs_at_start(_NoWorkers(), settings)  # type: ignore[arg-type]
    assert "stalled jobs not recovered" in caplog.text


def test_each_queue_worker_cuts_its_jobs_short_after_the_shutdown_grace() -> None:
    # On SIGTERM every queue's worker waits this long for its jobs, then cuts them short
    # (a run is closed and queued again: tests/runs/test_stalled_jobs.py), well inside
    # the Compose file's stop_grace_period (tests/deploy/test_compose_prod.py).
    settings = Settings(_env_file=None, worker_shutdown_grace_seconds=12)
    grace = {
        options["name"]: options["shutdown_graceful_timeout"] for options in queue_workers(settings)
    }
    assert grace == dict.fromkeys(
        ("runs", "webhooks", "webhook-dispatch", "healer-triage", "healer", "digest"), 12
    )
    assert Settings(_env_file=None).worker_shutdown_grace_seconds == 30


class _QueueWorkers:
    """Stands in for the procrastinate app in `_run_queue_workers`.

    A worker for a queue in `returns` returns at once, as procrastinate's does when its
    loop ends without a stop asked for. The others run until cancelled, then, as
    procrastinate's do, finish their jobs (a moment, longer for each later worker) and
    re-raise the cancellation; a second cancellation meanwhile cuts that short, which
    in procrastinate leaves the worker registered.
    """

    def __init__(self, returns: frozenset[str] = frozenset()) -> None:
        self.returns = returns
        self.started: list[str] = []
        self.cancelled: list[str] = []
        self.cut_short: list[str] = []

    async def run_worker_async(self, **options: Any) -> None:
        name = str(options["name"])
        self.started.append(name)
        if name in self.returns or not options["wait"]:
            return
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled.append(name)
            try:
                await asyncio.sleep(0.02 * len(self.cancelled))
            except asyncio.CancelledError:
                self.cut_short.append(name)
            raise


async def test_a_queue_worker_that_stops_on_its_own_stops_the_worker() -> None:
    # Its queue would otherwise go unserved while the process looked healthy; exiting
    # lets Docker restart the whole worker.
    app = _QueueWorkers(returns=frozenset({"webhook-dispatch"}))
    settings = Settings(_env_file=None)
    with pytest.raises(RuntimeError, match=r"webhook-dispatch.*stopped on its own"):
        await asyncio.wait_for(
            worker_module._run_queue_workers(
                app,  # type: ignore[arg-type]
                settings,
                wait=True,
                install_signal_handlers=False,
            ),
            timeout=10,
        )
    names = [options["name"] for options in queue_workers(settings)]
    assert sorted(app.cancelled) == sorted(name for name in names if name != "webhook-dispatch")
    assert app.cut_short == []


async def test_without_waiting_each_queue_worker_returns_once_its_queue_is_empty() -> None:
    # `wait=False` (the tests' drain) is not a stop on its own: every worker runs to the end.
    app = _QueueWorkers()
    settings = Settings(_env_file=None)
    await worker_module._run_queue_workers(
        app,  # type: ignore[arg-type]
        settings,
        wait=False,
        install_signal_handlers=False,
    )
    assert sorted(app.started) == sorted(options["name"] for options in queue_workers(settings))
    assert app.cancelled == []


async def test_a_stop_asked_for_is_not_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    # SIGTERM cancels every worker; procrastinate's re-raise the cancellation.
    stops: list[Callable[[], None]] = []

    @contextlib.contextmanager
    def on_stop(callback: Callable[[], None]) -> Any:
        stops.append(callback)
        yield

    monkeypatch.setattr("procrastinate.signals.on_stop", on_stop)  # the worker calls it
    app = _QueueWorkers()
    settings = Settings(_env_file=None)
    running = asyncio.create_task(
        worker_module._run_queue_workers(
            app,  # type: ignore[arg-type]
            settings,
            wait=True,
            install_signal_handlers=True,
        )
    )
    while len(app.started) < len(queue_workers(settings)):
        await asyncio.sleep(0.01)
    stops[0]()
    await asyncio.wait_for(running, timeout=10)
    assert sorted(app.cancelled) == sorted(app.started)
    assert app.cut_short == []  # each worker was asked to stop once, and finished


# --- W66: the figures of every source -------------------------------------------------- #


async def test_the_worker_shows_every_source_and_keeps_reading(
    fresh_database_url: str, tmp_path: Path, toy: RegisteredSource
) -> None:
    """A source without a schedule too, but not in the gauges that the alerts read."""
    key = f"byhand_{uuid.uuid4().hex[:8]}"
    off = _toy_copy(toy.path, tmp_path / key, key, enabled=False)
    await _published_run(
        fresh_database_url, key, datetime(2026, 12, 29, 5, 30, tzinfo=UTC), RunVerdict.HELD
    )
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    sessions = async_sessionmaker(engine)
    labels = {"source": key, "runs": "by hand", "check": "other"}
    try:
        async with worker_module.sources_shown(sessions, [off], [], every=0.01):
            held = REGISTRY.get_sample_value("lawc_source_state", labels | {"state": "held"})
            async with sessions.begin() as session:
                await session.execute(update(Run).values(verdict=RunVerdict.PUBLISHABLE))
            released = labels | {"state": "published", "check": "none"}
            async with asyncio.timeout(10):
                while REGISTRY.get_sample_value("lawc_source_state", released) != 1:
                    await asyncio.sleep(0.01)
    finally:
        await engine.dispose()
    assert held == 1
    assert REGISTRY.get_sample_value(LAST_GOOD, {"source": key}) is None


async def test_the_worker_shows_the_database_and_the_queue_and_keeps_reading(
    fresh_database_url: str,
) -> None:
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    due = {"queue": "webhooks", "state": "due"}
    try:
        async with worker_module.machine_shown(
            async_sessionmaker(engine), Settings(webhook_concurrency=3), [], every=0.01
        ):
            before = REGISTRY.get_sample_value("lawc_jobs", due)
            async with engine.begin() as connection:
                await connection.execute(
                    text(
                        "INSERT INTO procrastinate_jobs (queue_name, task_name) "
                        "VALUES ('webhooks', 'test')"
                    )
                )
            async with asyncio.timeout(10):
                while REGISTRY.get_sample_value("lawc_jobs", due) != 1:
                    await asyncio.sleep(0.01)
    finally:
        await engine.dispose()
    assert before == 0
    assert REGISTRY.get_sample_value("lawc_jobs_at_once", {"queue": "webhooks"}) == 3


async def test_the_worker_reads_every_registered_source_at_its_start(
    fresh_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    toy: RegisteredSource,
) -> None:
    key = f"start_{uuid.uuid4().hex[:8]}"
    enabled = _toy_copy(toy.path, tmp_path / key, key, enabled=True)
    off = _toy_copy(toy.path, tmp_path / f"{key}_off", f"{key}_off", enabled=False)

    async def schema_ready(conninfo: str) -> None:
        read = REGISTRY.get_sample_value("lawc_source_read_timestamp_seconds")
        assert read == 0, "nothing is read yet"
        # What each source is needs no database, which can be away for long here.
        for source in (key, f"{key}_off"):
            portal = {"source": source, "portal": "toy.example.test"}
            assert REGISTRY.get_sample_value("lawc_source_portal", portal) == 1
        assert REGISTRY.get_sample_value("lawc_source_counted_timestamp_seconds") == 0

    monkeypatch.setattr(worker_module, "create_app", lambda **kwargs: _NoWorkers())
    monkeypatch.setattr(worker_module, "wait_for_queue_schema", schema_ready)
    settings = Settings(
        _env_file=None, env="local", database_url=fresh_database_url, metrics_port=0
    )
    await worker_module.run_worker(settings, Registry([enabled, off]), wait=False)
    shown = {
        sample.labels["source"]
        for family in REGISTRY.collect()
        for sample in family.samples
        if sample.name == "lawc_source_state"
    }
    assert shown == {key, f"{key}_off"}
    assert REGISTRY.get_sample_value("lawc_source_read_timestamp_seconds")
    about = {
        sample.labels["source"]
        for family in REGISTRY.collect()
        for sample in family.samples
        if sample.name == "lawc_source_info"
    }
    assert about == {key, f"{key}_off"}
    assert REGISTRY.get_sample_value("lawc_source_counted_timestamp_seconds") is not None


@pytest.mark.parametrize("key", ["", "MADE UP KEY", "x.eyJleHAiOjE4MDAwMDAwMDB9.x"])
async def test_the_worker_starts_with_and_without_a_portals_key(
    fresh_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    toy: RegisteredSource,
    key: str,
) -> None:
    hosts = {
        host: policy.model_copy(update={"bearer_setting": "uk_fca_handbook_api_key"})
        for host, policy in toy.config.hosts.items()
    }
    keyed = replace(toy, config=toy.config.model_copy(update={"hosts": hosts}))
    labels = {
        "portal": "toy.example.test",
        "setting": "LAWC_UK_FCA_HANDBOOK_API_KEY",
        "ends": "15 Jan 2027 09:00 CET",
    }
    waited: list[float | None] = []

    async def schema_ready(conninfo: str) -> None:  # the database can be away for long here
        waited.append(REGISTRY.get_sample_value("lawc_fetch_key_end_timestamp_seconds", labels))

    monkeypatch.setattr(worker_module, "create_app", lambda **kwargs: _NoWorkers())
    monkeypatch.setattr(worker_module, "wait_for_queue_schema", schema_ready)
    settings = Settings(
        _env_file=None,
        env="local",
        database_url=fresh_database_url,
        metrics_port=0,
        uk_fca_handbook_api_key=SecretStr(key),
    )
    try:
        await worker_module.run_worker(settings, Registry([keyed]), wait=False)
    finally:
        KEY_END.clear()
    usable = key.startswith("x.")
    assert waited == [1_800_000_000 if usable else None]
    assert ("no request went to toy.example.test" in caplog.text) is not usable


async def test_a_reading_of_the_sources_that_fails_is_logged_once(
    caplog: pytest.LogCaptureFixture, empty_database_url: str, toy: RegisteredSource
) -> None:
    engine = create_async_engine(empty_database_url, poolclass=NullPool)
    try:
        with caplog.at_level(logging.WARNING, logger="lawc.worker"):
            async with worker_module.sources_shown(
                async_sessionmaker(engine), [toy], [], every=0.01
            ):
                await asyncio.sleep(0.3)
    finally:
        await engine.dispose()
    assert caplog.text.count("the sources' figures not read") == 1


# --- W67: what each source is, and the hourly count of its documents -------------------- #

COUNTED_AT = "lawc_source_counted_timestamp_seconds"


async def test_the_documents_are_counted_at_the_start_and_again(
    fresh_database_url: str, toy: RegisteredSource
) -> None:
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    DOCUMENT_COUNTS.show([], read_at=0)
    seen: set[float | None] = set()
    try:
        async with worker_module.documents_counted(async_sessionmaker(engine), [toy], every=0.01):
            async with asyncio.timeout(10):
                while len(seen) < 3:
                    seen.add(REGISTRY.get_sample_value(COUNTED_AT))
                    await asyncio.sleep(0.01)
    finally:
        await engine.dispose()


async def test_a_worker_that_stops_during_a_count_leaves_no_connection_open(
    fresh_database_url: str, monkeypatch: pytest.MonkeyPatch, toy: RegisteredSource
) -> None:
    """It starts counting at once, so one that stops soon always cuts a count off."""
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    counting = asyncio.Event()

    async def slow(sessions: async_sessionmaker[AsyncSession], *_: object) -> None:
        async with sessions() as session:
            await session.execute(text("SELECT 1"))
            counting.set()
            await session.execute(text("SELECT pg_sleep(30)"))

    monkeypatch.setattr(worker_module, "count_documents", slow)
    ours = "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
    try:
        async with asyncio.timeout(10):
            async with worker_module.documents_counted(async_sessionmaker(engine), [toy]):
                await counting.wait()
        left = [t for t in asyncio.all_tasks() if t.get_name().startswith("lawc read")]
        assert left == []
        async with asyncio.timeout(10), engine.connect() as connection:
            while await connection.scalar(text(ours)) != 1:  # this one
                await connection.rollback()  # Postgres lists the connections once a transaction
                await asyncio.sleep(0.02)
    finally:
        await engine.dispose()


async def test_a_count_that_hangs_holds_up_neither_the_start_nor_the_stop(
    monkeypatch: pytest.MonkeyPatch, toy: RegisteredSource
) -> None:
    counting = asyncio.Event()

    async def hang(*_: object) -> None:
        counting.set()
        while True:  # a session that closes on a silent database does not end at once
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.sleep(3)
                return

    monkeypatch.setattr(worker_module, "count_documents", hang)
    monkeypatch.setattr(worker_module, "READ_END_SECONDS", 0.1)
    async with asyncio.timeout(1):
        async with worker_module.documents_counted(cast(Any, None), [toy]):
            await counting.wait()


async def test_a_count_that_fails_is_tried_again_sooner_and_logged_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, toy: RegisteredSource
) -> None:
    tries = 0
    done = asyncio.Event()

    async def count(*_: object) -> None:
        nonlocal tries
        tries += 1
        if tries < 4:
            raise ConnectionError("the database is away")
        done.set()

    monkeypatch.setattr(worker_module, "count_documents", count)
    with caplog.at_level(logging.INFO, logger="lawc.worker"):
        async with worker_module.documents_counted(cast(Any, None), [toy], every=60, again=0.01):
            await asyncio.wait_for(done.wait(), timeout=5)
            await asyncio.sleep(0.1)
    assert tries == 4  # and after a good count it waits its hour
    assert caplog.text.count("the documents by type not read") == 1
    assert caplog.text.count("the documents by type are read again") == 1


async def test_a_count_that_takes_too_long_is_given_up(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, toy: RegisteredSource
) -> None:
    async def slow(*_: object) -> None:
        await asyncio.sleep(30)

    monkeypatch.setattr(worker_module, "count_documents", slow)
    monkeypatch.setattr(worker_module, "COUNT_SECONDS", 0.05)
    with caplog.at_level(logging.WARNING, logger="lawc.worker"):
        async with worker_module.documents_counted(cast(Any, None), [toy], again=60):
            async with asyncio.timeout(5):
                while "the documents by type not read" not in caplog.text:
                    await asyncio.sleep(0.01)


def test_the_database_gives_up_a_count_before_the_worker_does() -> None:
    assert COUNT_TIMEOUT_MS < worker_module.COUNT_SECONDS * 1000

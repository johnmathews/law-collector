"""Incidents (lawc.healer.incidents): the state machine, both stores and the alert gauge.

The store tests run against both stores: `InMemoryIncidentStore`, and `SqlIncidentStore`
on a private migrated Postgres database (W3's fixtures, loaded by path as
tests/healer/test_budget.py does; they skip without Postgres and fail instead under
`LAWC_REQUIRE_STACK=1`). Every gauge is on a `CollectorRegistry` of its own.
"""

import importlib.util
import json
import re
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from prometheus_client import CollectorRegistry
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from lawc.db.models import Run, RunVerdict, Source
from lawc.healer.incidents import (
    ACTIVE,
    ALERTING,
    TRANSITIONS,
    IncidentExistsError,
    IncidentMetrics,
    IncidentRecord,
    IncidentState,
    IncidentStore,
    IncidentTracker,
    InMemoryIncidentStore,
    InvalidTransitionError,
    SqlIncidentStore,
    StaleIncidentError,
    new_incident_key,
)
from lawc.health.checks import Check
from lawc.health.triage import DRIFT, TRANSIENT, Action, TriageDecision

TESTS = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
S = IncidentState


def _load_db_conftest() -> ModuleType:
    path = TESTS / "db" / "conftest.py"
    spec = importlib.util.spec_from_file_location("lawc_tests_incidents_db_fixtures", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_db = _load_db_conftest()
postgres_available = _db.postgres_available
template_database = _db.template_database
fresh_database_url = _db.fresh_database_url


class Clock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class Keys:
    def __init__(self) -> None:
        self.n = 0

    def __call__(self, now: datetime) -> str:
        self.n += 1
        return f"{now:%Y%m%d}-{self.n:06x}"


def decision(
    run_id: int,
    *,
    source: str = "toy_source",
    verdict: RunVerdict = RunVerdict.QUARANTINED,
    actions: tuple[Action, ...] = DRIFT,
) -> TriageDecision:
    return TriageDecision(
        run_id=run_id,
        source_key=source,
        verdict=verdict,
        reason="quarantined: expression.title blank in 100% of documents",
        actions=actions,
        checks=(Check.NULL_RATE,),
        route="changes",
        transient=False,
    )


# --- the stores ------------------------------------------------------------------ #


async def _runs(sessions: async_sessionmaker[AsyncSession]) -> list[int]:
    """Five runs of the toy source (the incident table points at real runs)."""
    async with sessions() as session, session.begin():
        source = Source(key="toy_source", name="Toy", jurisdiction="XX")
        other = Source(key="other_source", name="Other", jurisdiction="XX")
        session.add_all([source, other])
        await session.flush()
        runs = [Run(source_id=source.id) for _ in range(5)]
        session.add_all(runs)
        await session.flush()
        return [run.id for run in runs]


@pytest.fixture(params=["memory", "sql"])
def database(request: pytest.FixtureRequest) -> str | None:
    """None for the in-memory store, else a private database's URL (skips without one).

    Sync on purpose: the template database is migrated with Alembic, which runs its own
    event loop, so it cannot be first requested from inside an async fixture.
    """
    if request.param == "memory":
        return None
    return str(request.getfixturevalue("fresh_database_url"))


@pytest.fixture
async def store_and_runs(
    database: str | None,
) -> AsyncIterator[tuple[IncidentStore, list[int]]]:
    """Each store, with five run ids it can point at."""
    if database is None:
        yield InMemoryIncidentStore(), [101, 102, 103, 104, 105]
        return
    engine = create_async_engine(database, poolclass=NullPool)
    try:
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        yield SqlIncidentStore(sessions), await _runs(sessions)
    finally:
        await engine.dispose()


@pytest.fixture
def metrics() -> IncidentMetrics:
    return IncidentMetrics(CollectorRegistry())


@pytest.fixture
def clock() -> Clock:
    return Clock()


def make_tracker(store: IncidentStore, metrics: IncidentMetrics, clock: Clock) -> IncidentTracker:
    return IncidentTracker(store, metrics=metrics, clock=clock, new_key=Keys())


# --- the transition table -------------------------------------------------------- #


def test_the_states_are_the_plans_six() -> None:
    assert [s.value for s in IncidentState] == [
        "open",
        "investigating",
        "fix_proposed",
        "partly_healed",
        "unhealed",
        "healed",
    ]
    assert set(TRANSITIONS) == set(IncidentState)
    assert TRANSITIONS[S.HEALED] == frozenset()
    assert frozenset(IncidentState) - {S.HEALED} == ACTIVE
    assert set(ALERTING) == {S.FIX_PROPOSED, S.PARTLY_HEALED, S.UNHEALED}


def test_every_non_final_state_can_reach_healed() -> None:
    for start in ACTIVE:
        seen: set[IncidentState] = {start}
        frontier: list[IncidentState] = [start]
        while frontier:
            for nxt in TRANSITIONS[frontier.pop()]:
                if nxt not in seen:
                    seen.add(nxt)
                    frontier.append(nxt)
        assert S.HEALED in seen, start


def test_an_outcome_needs_an_investigation_first() -> None:
    for outcome in (S.FIX_PROPOSED, S.PARTLY_HEALED):
        sources = {state for state, targets in TRANSITIONS.items() if outcome in targets}
        assert sources == {S.INVESTIGATING}, outcome


def test_keys_name_the_day_and_are_branch_safe() -> None:
    key = new_incident_key(NOW)
    assert key.startswith("20261215-")
    assert len(key) == len("20261215-") + 6
    assert new_incident_key(NOW) != key


# --- the lifecycle, on both stores ----------------------------------------------- #


async def test_a_drift_decision_opens_one_incident_and_later_failures_join_it(
    store_and_runs: tuple[IncidentStore, list[int]], metrics: IncidentMetrics, clock: Clock
) -> None:
    store, runs = store_and_runs
    tracker = make_tracker(store, metrics, clock)

    opened = await tracker.on_triage(decision(runs[0]))
    assert opened is not None
    assert opened.state is S.OPEN
    assert (opened.run_id, opened.last_run_id) == (runs[0], runs[0])
    assert opened.checks == ("null_rate",)
    assert opened.route == "changes"
    assert metrics.value("toy_source", S.OPEN) == 1

    clock.now += timedelta(days=1)
    joined = await tracker.on_triage(decision(runs[1]))
    assert joined is not None
    assert joined.key == opened.key
    assert (joined.run_id, joined.last_run_id) == (runs[0], runs[1])
    assert joined.updated_at == clock.now
    assert await store.counts() == {("toy_source", S.OPEN): 1}


@pytest.mark.parametrize("outcome", [S.FIX_PROPOSED, S.PARTLY_HEALED, S.UNHEALED])
async def test_a_join_changes_neither_the_state_nor_the_sessions_spent(
    store_and_runs: tuple[IncidentStore, list[int]],
    metrics: IncidentMetrics,
    clock: Clock,
    outcome: IncidentState,
) -> None:
    """Also for another fault: it buys no session, and the first reason stays (W77)."""
    store, runs = store_and_runs
    tracker = make_tracker(store, metrics, clock)
    opened = await tracker.on_triage(decision(runs[0]))
    assert opened is not None
    before = await tracker.transition(
        opened, S.INVESTIGATING, detail="a session starts", attempts=1
    )
    before = await tracker.transition(before, outcome, detail="it ended")

    other = replace(decision(runs[1]), reason="another fault", checks=(Check.PARSE_FAILURES,))
    after = await tracker.on_triage(other)
    assert after is not None
    assert (after.state, after.attempts) == (outcome, 1)
    assert (after.reason, after.checks) == (before.reason, before.checks)
    assert after.last_run_id == runs[1]


async def test_transient_and_held_decisions_open_nothing(
    store_and_runs: tuple[IncidentStore, list[int]], metrics: IncidentMetrics, clock: Clock
) -> None:
    store, runs = store_and_runs
    tracker = make_tracker(store, metrics, clock)
    assert await tracker.on_triage(decision(runs[0], actions=TRANSIENT)) is None
    held = decision(runs[1], verdict=RunVerdict.HELD, actions=(Action.AWAIT_RELEASE,))
    assert await tracker.on_triage(held) is None
    ok = decision(runs[2], verdict=RunVerdict.PUBLISHABLE, actions=())
    assert await tracker.on_triage(ok) is None
    assert await store.counts() == {}


async def test_a_publishable_run_heals_the_active_incident(
    store_and_runs: tuple[IncidentStore, list[int]], metrics: IncidentMetrics, clock: Clock
) -> None:
    store, runs = store_and_runs
    tracker = make_tracker(store, metrics, clock)
    incident = await tracker.on_triage(decision(runs[0]))
    assert incident is not None
    incident = await tracker.transition(incident, S.INVESTIGATING, detail="session 1")
    incident = await tracker.transition(incident, S.FIX_PROPOSED, detail="PR 7", attempts=1)
    assert metrics.value("toy_source", S.FIX_PROPOSED) == 1

    clock.now += timedelta(hours=30)
    ok = decision(runs[1], verdict=RunVerdict.PUBLISHABLE, actions=())
    healed = await tracker.on_triage(ok)

    assert healed is not None
    assert healed.state is S.HEALED
    assert healed.closed_at == clock.now
    assert healed.last_run_id == runs[1]
    assert healed.detail == f"run {runs[1]} published"
    assert await store.active_for("toy_source") is None
    assert metrics.value("toy_source", S.FIX_PROPOSED) == 0
    assert metrics.value("toy_source", S.HEALED) == 1

    # A later failure opens a new incident: healed is final.
    again = await tracker.on_triage(decision(runs[2]))
    assert again is not None
    assert again.key != incident.key
    assert again.state is S.OPEN


@pytest.mark.parametrize("state", [S.OPEN, S.FIX_PROPOSED, S.PARTLY_HEALED, S.UNHEALED])
async def test_a_run_that_got_too_little_closes_no_incident(
    store_and_runs: tuple[IncidentStore, list[int]],
    metrics: IncidentMetrics,
    clock: Clock,
    state: IncidentState,
) -> None:
    """It published what it found, and says nothing about the documents that it did not get:
    not of a repair either, whose own run it may be."""
    store, runs = store_and_runs
    tracker = make_tracker(store, metrics, clock)
    incident = await tracker.on_triage(decision(runs[0]))
    assert incident is not None
    if state is not S.OPEN:
        incident = await tracker.transition(incident, S.INVESTIGATING, detail="session 1")
        incident = await tracker.transition(incident, state, detail="PR 7", attempts=1)

    ok = decision(runs[1], verdict=RunVerdict.PUBLISHABLE, actions=())
    assert await tracker.on_triage(replace(ok, short=True)) is None  # so no session is queued
    assert await store.active_for("toy_source") == incident

    closed = await tracker.on_triage(replace(ok, run_id=runs[2]))  # a whole run does
    assert closed is not None and closed.state is S.HEALED


async def test_a_publishable_run_during_a_session_leaves_the_incident_to_the_driver(
    store_and_runs: tuple[IncidentStore, list[int]], metrics: IncidentMetrics, clock: Clock
) -> None:
    # `investigating` cannot move to `healed` (TRANSITIONS): the session's own outcome
    # comes first, and the next publishable run closes the incident.
    store, runs = store_and_runs
    tracker = make_tracker(store, metrics, clock)
    incident = await tracker.on_triage(decision(runs[0]))
    assert incident is not None
    incident = await tracker.transition(incident, S.INVESTIGATING, detail="session 1")

    ok = decision(runs[1], verdict=RunVerdict.PUBLISHABLE, actions=())
    during = await tracker.on_triage(ok)

    assert during is not None
    assert during.state is S.INVESTIGATING
    assert (await store.active_for("toy_source")) == during
    fixed = await tracker.transition(during, S.FIX_PROPOSED, detail="PR 7")
    closed = await tracker.on_triage(decision(runs[2], verdict=RunVerdict.PUBLISHABLE, actions=()))
    assert closed is not None
    assert closed.key == fixed.key
    assert closed.state is S.HEALED


async def test_moves_outside_the_table_are_refused(
    store_and_runs: tuple[IncidentStore, list[int]], metrics: IncidentMetrics, clock: Clock
) -> None:
    store, runs = store_and_runs
    tracker = make_tracker(store, metrics, clock)
    incident = await tracker.open(decision(runs[0]))
    with pytest.raises(InvalidTransitionError, match="open cannot move to fix_proposed"):
        await tracker.transition(incident, S.FIX_PROPOSED, detail="skipping the session")
    stored = await store.get(incident.key)
    assert stored is not None
    assert stored.state is S.OPEN


async def test_a_move_from_a_stale_copy_is_refused(
    store_and_runs: tuple[IncidentStore, list[int]], metrics: IncidentMetrics, clock: Clock
) -> None:
    store, runs = store_and_runs
    tracker = make_tracker(store, metrics, clock)
    incident = await tracker.open(decision(runs[0]))
    await tracker.transition(incident, S.INVESTIGATING, detail="worker one")
    with pytest.raises(StaleIncidentError):
        await tracker.transition(incident, S.INVESTIGATING, detail="worker two")


async def test_one_active_incident_per_source(
    store_and_runs: tuple[IncidentStore, list[int]], metrics: IncidentMetrics, clock: Clock
) -> None:
    store, runs = store_and_runs
    tracker = make_tracker(store, metrics, clock)
    first = await tracker.open(decision(runs[0]))
    second = replace(first, key="20261215-ffffff", run_id=runs[1], last_run_id=runs[1])
    with pytest.raises(IncidentExistsError):
        await store.create(second)
    # Another source is independent.
    other = await tracker.open(decision(runs[2], source="other_source"))
    assert other.key != first.key
    assert await store.counts() == {("toy_source", S.OPEN): 1, ("other_source", S.OPEN): 1}


async def test_the_whole_record_round_trips(
    store_and_runs: tuple[IncidentStore, list[int]], metrics: IncidentMetrics, clock: Clock
) -> None:
    store, runs = store_and_runs
    tracker = make_tracker(store, metrics, clock)
    incident = await tracker.open(decision(runs[0]))
    incident = await tracker.transition(
        incident, S.INVESTIGATING, detail="session", attempts=1, session_key="k-1"
    )
    clock.now += timedelta(minutes=5)
    done = await tracker.transition(
        incident,
        S.PARTLY_HEALED,
        detail="3 of 4 fixtures pass",
        proposal={"diff": "--- a/x", "files": ["x"], "report": {"confidence": "low"}},
        replay={"passed": 3, "total": 4, "fixtures": []},
        branch="heal/toy_source/k",
        pr_number=12,
        pr_url="https://github.example.test/pull/12",
    )
    stored = await store.get(incident.key)
    assert stored == done
    assert stored.updated_at == clock.now
    assert await store.active_for("toy_source") == done


# --- a session lost mid-way ------------------------------------------------------ #


def test_a_lost_session_can_leave_investigating_for_unhealed() -> None:
    # The sweep's move: already in the table (a session that gives up takes it too).
    assert S.UNHEALED in TRANSITIONS[S.INVESTIGATING]
    assert S.HEALED not in TRANSITIONS[S.INVESTIGATING]


async def test_a_stale_investigating_incident_is_swept_to_unhealed(
    store_and_runs: tuple[IncidentStore, list[int]], metrics: IncidentMetrics, clock: Clock
) -> None:
    # A worker killed mid-session (a deploy) never ends its session: past twice the
    # session timeout, the incident is `unhealed` ("session lost"), so it alerts and
    # can be healed again.
    store, runs = store_and_runs
    tracker = make_tracker(store, metrics, clock)
    assert tracker.stale_after == timedelta(hours=1)  # 2 x the default 1800 s
    incident = await tracker.open(decision(runs[0]))
    started = clock.now
    incident = await tracker.transition(incident, S.INVESTIGATING, detail="session", attempts=1)
    assert incident.investigating_since == started

    clock.now += timedelta(hours=1, seconds=1)
    swept = await tracker.sweep_stale()

    assert [i.key for i in swept] == [incident.key]
    stored = await store.get(incident.key)
    assert stored is not None
    assert stored.state is S.UNHEALED
    assert stored.detail is not None and stored.detail.startswith("session lost")
    assert stored.investigating_since is None
    assert stored.attempts == 1  # the lost session still counts
    assert metrics.value("toy_source", S.UNHEALED) == 1
    assert metrics.value("toy_source", S.INVESTIGATING) == 0
    assert await tracker.sweep_stale() == []


async def test_a_live_investigating_incident_is_left_alone(
    store_and_runs: tuple[IncidentStore, list[int]], metrics: IncidentMetrics, clock: Clock
) -> None:
    store, runs = store_and_runs
    tracker = make_tracker(store, metrics, clock)
    incident = await tracker.open(decision(runs[0]))
    incident = await tracker.transition(incident, S.INVESTIGATING, detail="session")
    # A later failure joins it mid-session: that moves `updated_at`, not the start.
    clock.now += timedelta(minutes=50)
    joined = await tracker.open(decision(runs[1]))
    assert joined.investigating_since == incident.investigating_since

    clock.now += timedelta(minutes=9)  # 59 minutes in: still within twice the timeout
    assert await tracker.sweep_stale() == []
    stored = await store.get(incident.key)
    assert stored is not None and stored.state is S.INVESTIGATING
    clock.now += timedelta(minutes=2)  # a join does not keep a lost session alive
    assert [i.key for i in await tracker.sweep_stale()] == [incident.key]


async def test_a_publishable_run_heals_a_stale_investigating_incident(
    store_and_runs: tuple[IncidentStore, list[int]], metrics: IncidentMetrics, clock: Clock
) -> None:
    store, runs = store_and_runs
    tracker = make_tracker(store, metrics, clock)
    incident = await tracker.open(decision(runs[0]))
    await tracker.transition(incident, S.INVESTIGATING, detail="session")
    clock.now += timedelta(hours=3)

    healed = await tracker.on_triage(decision(runs[1], verdict=RunVerdict.PUBLISHABLE, actions=()))

    assert healed is not None
    assert healed.state is S.HEALED
    assert healed.detail == f"run {runs[1]} published"
    assert await store.active_for("toy_source") is None
    assert metrics.value("toy_source", S.INVESTIGATING) == 0


async def test_the_sweep_loses_a_race_with_the_session_cleanly(
    metrics: IncidentMetrics, clock: Clock
) -> None:
    # The session ends between the sweep's read and its move: the session's outcome wins.
    store = InMemoryIncidentStore()
    tracker = make_tracker(store, metrics, clock)
    incident = await tracker.open(decision(1))
    investigating = await tracker.transition(incident, S.INVESTIGATING, detail="session")
    clock.now += timedelta(hours=2)
    original = store.investigating
    ended: list[bool] = []

    async def then_the_session_ends() -> list[IncidentRecord]:
        found = await original()
        if not ended:  # once: the gauge's refresh reads the store too
            ended.append(True)
            await tracker.transition(investigating, S.FIX_PROPOSED, detail="PR 7")
        return found

    store.investigating = then_the_session_ends  # type: ignore[method-assign]
    assert await tracker.sweep_stale() == []
    stored = await store.get(incident.key)
    assert stored is not None and stored.state is S.FIX_PROPOSED


async def test_the_investigating_gauge_is_the_sessions_start_time(
    metrics: IncidentMetrics, clock: Clock
) -> None:
    store = InMemoryIncidentStore()
    tracker = make_tracker(store, metrics, clock)
    incident = await tracker.open(decision(1))
    assert metrics.investigating_since("toy_source") == 0
    incident = await tracker.transition(incident, S.INVESTIGATING, detail="session")
    assert metrics.investigating_since("toy_source") == NOW.timestamp()
    clock.now += timedelta(minutes=20)
    await tracker.refresh_metrics()
    assert metrics.investigating_since("toy_source") == NOW.timestamp()  # the start, kept
    await tracker.transition(incident, S.UNHEALED, detail="gave up")
    assert metrics.investigating_since("toy_source") == 0  # 0 resolves the alert


# --- the gauge ------------------------------------------------------------------- #


async def test_the_gauge_counts_each_state_and_returns_to_zero(
    metrics: IncidentMetrics, clock: Clock
) -> None:
    store = InMemoryIncidentStore()
    tracker = make_tracker(store, metrics, clock)
    incident = await tracker.open(decision(1))
    incident = await tracker.transition(incident, S.INVESTIGATING, detail="s")
    incident = await tracker.transition(incident, S.UNHEALED, detail="gave up")
    assert metrics.value("toy_source", S.UNHEALED) == 1
    assert metrics.value("toy_source", S.INVESTIGATING) == 0
    for state in IncidentState:  # every state is exported, so an alert can resolve
        sample = metrics.registry.get_sample_value(
            "lawc_healer_incidents", {"source": "toy_source", "state": state.value}
        )
        assert sample is not None, state

    await tracker.on_triage(decision(2, verdict=RunVerdict.PUBLISHABLE, actions=()))
    assert metrics.value("toy_source", S.UNHEALED) == 0
    assert metrics.value("toy_source", S.HEALED) == 1


async def test_refresh_metrics_rebuilds_the_gauge_from_the_store(
    metrics: IncidentMetrics, clock: Clock
) -> None:
    now = NOW
    store = InMemoryIncidentStore(
        {
            "a": IncidentRecord("a", "nl_bwb", S.UNHEALED, 1, 1, "r", now, now),
            "b": IncidentRecord("b", "nl_op", S.FIX_PROPOSED, 2, 2, "r", now, now),
        }
    )
    await IncidentTracker(store, metrics=metrics, clock=clock).refresh_metrics()
    assert metrics.value("nl_bwb", S.UNHEALED) == 1
    assert metrics.value("nl_op", S.FIX_PROPOSED) == 1
    assert metrics.value("nl_op", S.UNHEALED) == 0


async def test_a_race_to_open_joins_the_winner(metrics: IncidentMetrics, clock: Clock) -> None:
    """Two workers read 'no active incident' at once: the loser joins the winner's."""
    store = InMemoryIncidentStore()
    tracker = make_tracker(store, metrics, clock)
    winner = IncidentRecord("w", "toy_source", S.OPEN, 1, 1, "r", NOW, NOW)

    original = store.active_for
    calls = 0

    async def stale_once(source_key: str) -> IncidentRecord | None:
        nonlocal calls
        calls += 1
        if calls == 1:
            await store.create(winner)  # the other worker wins between read and write
            return None
        return await original(source_key)

    store.active_for = stale_once  # type: ignore[method-assign]
    joined = await tracker.open(decision(2))
    assert joined.key == "w"
    assert joined.last_run_id == 2


# --- the alerts ------------------------------------------------------------------ #


def _alert_rules() -> list[dict[str, Any]]:
    alerts = TESTS.parent / "deploy" / "grafana" / "alerts"
    return [
        rule
        for path in sorted(alerts.glob("*.json"))
        for group in json.loads(path.read_text(encoding="utf-8"))["groups"]
        for rule in group["rules"]
    ]


@pytest.mark.parametrize("state", ALERTING, ids=lambda s: s.value)
def test_each_alerting_state_pages_the_owner_exactly_once(state: IncidentState) -> None:
    """fix_proposed and partly_healed are in healer.json; unhealed is in health.json (W10)."""
    query = f'lawc_healer_incidents{{state="{state.value}"}}'
    rules = [
        rule
        for rule in _alert_rules()
        if any(query in str(d["model"].get("expr", "")) for d in rule["data"])
    ]
    assert len(rules) == 1, [rule["title"] for rule in rules]
    (rule,) = rules
    assert rule["notification_settings"]["receiver"] == "Pushover"
    assert rule["condition"] in {d["refId"] for d in rule["data"]}
    assert rule["noDataState"] == "OK"
    assert "{{ $labels.source }}" in rule["annotations"]["summary"]
    (threshold,) = [d for d in rule["data"] if d["model"].get("type") == "threshold"]
    assert threshold["model"]["conditions"][0]["evaluator"] == {"params": [0], "type": "gt"}


def test_no_alert_reads_a_state_that_does_not_exist() -> None:
    states = {
        match
        for rule in _alert_rules()
        for d in rule["data"]
        for match in re.findall(
            r'lawc_healer_incidents\{state="(\w+)"\}', str(d["model"].get("expr", ""))
        )
    }
    assert states <= {state.value for state in IncidentState}


def test_an_incident_investigating_past_twice_the_session_timeout_pages_the_owner() -> None:
    # The sweep moves a lost session's incident to `unhealed`; this alert is for a worker
    # that hangs instead, or a sweep that cannot run.
    from lawc.config import Settings

    metric = "lawc_healer_investigating_since_timestamp_seconds"
    rules = [
        rule
        for rule in _alert_rules()
        if any(metric in str(d["model"].get("expr", "")) for d in rule["data"])
    ]
    assert len(rules) == 1, [rule["title"] for rule in rules]
    (rule,) = rules
    (query,) = [d for d in rule["data"] if metric in str(d["model"].get("expr", ""))]
    expr = query["model"]["expr"]
    assert "time() - " in expr
    assert f"{metric} > 0" in expr  # 0: no incident is investigating
    assert rule["notification_settings"]["receiver"] == "Pushover"
    assert rule["noDataState"] == "OK"
    assert "{{ $labels.source }}" in rule["annotations"]["summary"]
    (threshold,) = [d for d in rule["data"] if d["model"].get("type") == "threshold"]
    (limit,) = threshold["model"]["conditions"][0]["evaluator"]["params"]
    assert threshold["model"]["conditions"][0]["evaluator"]["type"] == "gt"
    assert limit == 2 * Settings(_env_file=None).healer_session_timeout_seconds

"""The baseline query against Postgres: which earlier runs count, and the last good run.

Each test seeds runs in its own migrated database (`run_env`), so they run under xdist.
"""

from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from prometheus_client import CollectorRegistry
from sqlalchemy import select

from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Run, RunKind, RunStatus, RunVerdict, Source
from lawc.health import (
    Action,
    HealthEvaluator,
    HealthMetrics,
    TriageDecision,
    load_baseline,
    restore_last_good,
)
from lawc.pipeline import publish_run
from lawc.pipeline.verdicts import RunFacts
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.health.conftest import AddRun

WEEK = timedelta(weeks=1)


async def _facts(run_env: RunEnvironment, run_id: int) -> RunFacts:
    async with run_env.session_factory() as session:
        run = await session.get(Run, run_id)
        assert run is not None
        source = await session.get(Source, run.source_id)
        assert source is not None
    return RunFacts(
        id=run.id,
        source_id=run.source_id,
        source_key=source.key,
        kind=RunKind(run.kind),
        status=RunStatus(run.status),
        error=run.error,
        discovered_count=run.discovered_count,
        fetched_count=run.fetched_count,
        parsed_count=run.parsed_count,
        failed_count=run.failed_count,
        stats=dict(run.stats),
    )


async def test_only_good_runs_on_the_same_weekday_within_28_days_count(
    run_env: RunEnvironment, toy: RegisteredSource, add_run: "AddRun", monday: datetime
) -> None:
    # Counted: three earlier Mondays, the oldest exactly 28 days back, one of them manual.
    await add_run(started_at=monday - WEEK, volume=101)
    await add_run(started_at=monday - 2 * WEEK, volume=102, kind=RunKind.MANUAL)
    await add_run(started_at=monday - 4 * WEEK, volume=104)
    # Not counted, each for one reason.
    await add_run(started_at=monday - 3 * WEEK, volume=1, verdict=RunVerdict.QUARANTINED)
    await add_run(started_at=monday - 3 * WEEK + timedelta(hours=1), volume=2, verdict=None)
    await add_run(
        started_at=monday - 3 * WEEK + timedelta(hours=2),
        volume=3,
        status=RunStatus.FAILED,
        verdict=RunVerdict.QUARANTINED,
    )
    await add_run(started_at=monday - WEEK + timedelta(hours=3), volume=4, kind=RunKind.BACKFILL)
    await add_run(started_at=monday - timedelta(days=1), volume=5)  # a Sunday
    await add_run(started_at=monday - 5 * WEEK, volume=6)  # 35 days back
    await add_run(started_at=monday + WEEK, volume=7)  # after this run
    async with run_env.session_factory.begin() as session:
        other = Source(key="other_source", name="Other", jurisdiction="XX")
        session.add(other)
        await session.flush()
        other_id = other.id
    await add_run(started_at=monday - WEEK, volume=8, source_id=other_id)

    run_id = await add_run(started_at=monday, volume=50, verdict=None)
    async with run_env.session_factory() as session:
        baseline = await load_baseline(session, await _facts(run_env, run_id), toy.config, days=28)

    assert sorted(baseline.volumes) == [101, 102, 104]
    assert baseline.weekday == 0
    assert baseline.days == 28
    # The source's latest good run other than this one, whatever its weekday or start.
    assert baseline.last_good_at == monday + WEEK + timedelta(minutes=10)
    assert baseline.run_finished_at == monday + timedelta(minutes=10)


async def test_a_run_that_got_too_little_is_no_measure(
    run_env: RunEnvironment, toy: RegisteredSource, add_run: "AddRun", monday: datetime
) -> None:
    short = {"short": {"why": "empty", "due": 0, "back": 0, "missing": []}}
    await add_run(started_at=monday - timedelta(weeks=1), volume=0, stats=short)
    await add_run(started_at=monday - timedelta(weeks=2), volume=90)
    run_id = await add_run(started_at=monday, verdict=None)
    async with run_env.session_factory() as session:
        baseline = await load_baseline(session, await _facts(run_env, run_id), toy.config, days=28)
    assert baseline.volumes == (90,)


async def test_the_weekday_is_the_one_in_the_sources_timezone(
    run_env: RunEnvironment, toy: RegisteredSource, add_run: "AddRun", monday: datetime
) -> None:
    # 23:30 UTC on a Sunday is already Monday in Amsterdam, the toy's schedule timezone.
    late_sunday = monday.replace(hour=23, minute=30) - timedelta(days=1)
    await add_run(started_at=late_sunday - WEEK, volume=11)
    # 23:30 UTC on a Monday is Tuesday in Amsterdam: not counted.
    await add_run(started_at=monday.replace(hour=23, minute=30) - WEEK, volume=12)
    run_id = await add_run(started_at=late_sunday, volume=10, verdict=None)
    async with run_env.session_factory() as session:
        baseline = await load_baseline(session, await _facts(run_env, run_id), toy.config, days=28)
    assert baseline.volumes == (11,)
    assert baseline.weekday == 0


async def test_runs_of_one_day_are_one_sample_and_the_last_counts(
    run_env: RunEnvironment, toy: RegisteredSource, add_run: "AddRun", monday: datetime
) -> None:
    """On 30 December 2026 the EU ran three times by hand, which looked like three Wednesdays."""
    day = monday - WEEK
    await add_run(started_at=day + timedelta(hours=2), volume=299)  # stored first, started last
    await add_run(started_at=day, volume=307, kind=RunKind.MANUAL)
    await add_run(started_at=day + timedelta(hours=1), volume=303, kind=RunKind.MANUAL)
    run_id = await add_run(started_at=monday, volume=50, verdict=None)

    async with run_env.session_factory() as session:
        baseline = await load_baseline(session, await _facts(run_env, run_id), toy.config, days=28)

    assert baseline.volumes == (299,)


async def test_a_day_ends_at_midnight_in_the_sources_timezone(
    run_env: RunEnvironment, toy: RegisteredSource, add_run: "AddRun", monday: datetime
) -> None:
    """In December that is 23:00 UTC."""
    day = (monday - WEEK).replace(hour=0, minute=0)
    # Monday 00:30 and 09:00 in Amsterdam: two dates in UTC, one day there.
    await add_run(started_at=day - timedelta(minutes=30), volume=11)
    await add_run(started_at=day + timedelta(hours=8), volume=12)
    # Tuesday 00:30 in Amsterdam: the same date in UTC, the next day there.
    await add_run(started_at=day + timedelta(hours=23, minutes=30), volume=13)
    run_id = await add_run(started_at=monday, volume=50, verdict=None)

    async with run_env.session_factory() as session:
        baseline = await load_baseline(session, await _facts(run_env, run_id), toy.config, days=28)

    assert baseline.volumes == (12,)


async def test_a_first_run_has_no_baseline(
    run_env: RunEnvironment, toy: RegisteredSource, add_run: "AddRun"
) -> None:
    run_id = await add_run(verdict=None)
    async with run_env.session_factory() as session:
        baseline = await load_baseline(session, await _facts(run_env, run_id), toy.config, days=28)
    assert (baseline.volumes, baseline.last_good_at) == ((), None)


async def test_the_evaluator_sets_the_last_good_gauge_from_the_database(
    run_env: RunEnvironment, toy: RegisteredSource, add_run: "AddRun", monday: datetime
) -> None:
    registry = CollectorRegistry()
    evaluator = HealthEvaluator(metrics=HealthMetrics(registry))
    labels = {"source": "toy_source"}
    good_id = await add_run(started_at=monday - WEEK)

    # A quarantined run keeps the previous good run's time.
    bad_id = await add_run(started_at=monday, status=RunStatus.FAILED, verdict=None)
    outcome = await publish_run(
        run_env.session_factory, bad_id, config=toy.config, provider=evaluator
    )
    assert outcome.verdict is RunVerdict.QUARANTINED
    async with run_env.session_factory() as session:
        good = await session.get(Run, good_id)
    assert good is not None and good.finished_at is not None
    last_good = "lawc_health_last_good_run_timestamp_seconds"
    assert registry.get_sample_value(last_good, labels) == good.finished_at.timestamp()

    # A publishable run moves it to its own finish.
    next_id = await add_run(started_at=monday + timedelta(hours=1), verdict=None)
    outcome = await publish_run(
        run_env.session_factory, next_id, config=toy.config, provider=evaluator
    )
    assert outcome.verdict is RunVerdict.PUBLISHABLE, outcome.reason
    expected = monday + timedelta(hours=1, minutes=10)
    assert registry.get_sample_value(last_good, labels) == expected.timestamp()


async def test_restore_last_good_reads_every_named_source(
    run_env: RunEnvironment, add_run: "AddRun", monday: datetime
) -> None:
    registry = CollectorRegistry()
    await add_run(started_at=monday - WEEK)
    await add_run(started_at=monday, verdict=RunVerdict.QUARANTINED)
    restored = await restore_last_good(
        run_env.session_factory, ["toy_source", "never_ran"], HealthMetrics(registry)
    )
    expected = (monday - WEEK + timedelta(minutes=10)).timestamp()
    assert restored == {"toy_source": monday - WEEK + timedelta(minutes=10)}
    name = "lawc_health_last_good_run_timestamp_seconds"
    assert registry.get_sample_value(name, {"source": "toy_source"}) == expected
    assert registry.get_sample_value(name, {"source": "never_ran"}) is None


async def test_the_baseline_reads_only_inside_the_publish_transaction(
    run_env: RunEnvironment, toy: RegisteredSource, add_run: "AddRun", monday: datetime
) -> None:
    # Judging writes nothing of its own: the run row changes only by publish_run's record.
    run_id = await add_run(started_at=monday, verdict=None)
    before = await _facts(run_env, run_id)
    await publish_run(
        run_env.session_factory,
        run_id,
        config=toy.config,
        provider=HealthEvaluator(metrics=HealthMetrics(CollectorRegistry())),
    )
    async with run_env.session_factory() as session:
        stats = await session.scalar(select(Run.stats).where(Run.id == run_id))
    assert stats is not None
    assert stats == {**before.stats, "publish": stats["publish"]}


async def test_the_triage_hook_gets_each_decision_and_fails_closed(
    run_env: RunEnvironment, toy: RegisteredSource, add_run: "AddRun", monday: datetime
) -> None:
    decisions: list[TriageDecision] = []

    async def collect(decision: TriageDecision) -> None:
        decisions.append(decision)

    registry = CollectorRegistry()
    metrics = HealthMetrics(registry)
    run_id = await add_run(started_at=monday, status=RunStatus.FAILED, verdict=None)
    evaluator = HealthEvaluator(metrics=metrics, on_triage=collect)
    await publish_run(run_env.session_factory, run_id, config=toy.config, provider=evaluator)
    (decision,) = decisions
    assert (decision.run_id, decision.verdict) == (run_id, RunVerdict.QUARANTINED)
    assert decision.actions == (Action.QUARANTINE, Action.TRY_FALLBACK_ROUTE, Action.OPEN_INCIDENT)

    async def broken(decision: TriageDecision) -> None:
        raise RuntimeError("the incident store is down")

    healthy_id = await add_run(started_at=monday + timedelta(hours=1), verdict=None)
    evaluator = HealthEvaluator(metrics=metrics, on_triage=broken)
    outcome = await publish_run(
        run_env.session_factory, healthy_id, config=toy.config, provider=evaluator
    )
    assert outcome.verdict is RunVerdict.QUARANTINED
    assert "the incident store is down" in outcome.reason
    # The gauges show the stored verdict, not the evaluator's `publishable`, and no run
    # of the source was ever published, so there is still no last good run.
    labels = {"source": "toy_source"}
    verdicts = {
        verdict.value: registry.get_sample_value(
            "lawc_health_run_verdict", {**labels, "verdict": verdict.value}
        )
        for verdict in RunVerdict
    }
    assert verdicts == {"publishable": 0, "quarantined": 1, "held": 0, "blocked": 0}
    last_good = "lawc_health_last_good_run_timestamp_seconds"
    assert registry.get_sample_value(last_good, labels) is None

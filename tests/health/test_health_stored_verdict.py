"""The health gauges follow the verdict `publish_run` stores, never one it did not.

The evaluator decides inside the publish transaction, but nothing it decided reaches the
verdict gauge, the last-good gauge or the counters until the verdict is committed: a hook
that raises turns the run `quarantined`, and a transaction that fails moves nothing.
Each test has its own registry and database, so they run under xdist.
"""

from dataclasses import replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from prometheus_client import CollectorRegistry

from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Run, RunStatus, RunVerdict
from lawc.health import (
    Baseline,
    HealthEvaluator,
    HealthMetrics,
    Judgement,
    TriageDecision,
    assess,
    triage,
)
from lawc.health import evaluator as health_evaluator
from lawc.pipeline import PublishOutcome, publish_run
from lawc.pipeline import publish as publish_module
from lawc.pipeline.verdicts import ChangeSummary
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.health.conftest import AddRun, MakeReview

SOURCE = {"source": "toy_source"}


def _value(metrics: HealthMetrics, name: str, **labels: str) -> float | None:
    return metrics.registry.get_sample_value(name, {**SOURCE, **labels})


def _shows(metrics: HealthMetrics) -> list[str]:
    """The verdicts the verdict gauge shows as 1 (exactly one, when it is consistent)."""
    return [
        verdict.value
        for verdict in RunVerdict
        if _value(metrics, "lawc_health_run_verdict", verdict=verdict.value) == 1
    ]


async def _broken(decision: TriageDecision) -> None:
    raise RuntimeError("the incident store is down")


async def _finished_at(run_env: RunEnvironment, run_id: int) -> datetime:
    async with run_env.session_factory() as session:
        run = await session.get(Run, run_id)
    assert run is not None and run.finished_at is not None
    return run.finished_at


async def test_a_hook_that_raises_shows_quarantined_and_keeps_the_last_good_run(
    run_env: RunEnvironment, toy: RegisteredSource, add_run: "AddRun", monday: datetime
) -> None:
    metrics = HealthMetrics(CollectorRegistry())
    good_id = await add_run(started_at=monday - timedelta(weeks=1), verdict=None)
    good = await publish_run(
        run_env.session_factory,
        good_id,
        config=toy.config,
        provider=HealthEvaluator(metrics=metrics),
    )
    assert good.verdict is RunVerdict.PUBLISHABLE, good.reason
    last_good = (await _finished_at(run_env, good_id)).timestamp()

    # Healthy by every check, but the hook fails, so the run is stored quarantined.
    run_id = await add_run(started_at=monday, verdict=None)
    evaluator = HealthEvaluator(metrics=metrics, on_triage=_broken)
    outcome = await publish_run(
        run_env.session_factory, run_id, config=toy.config, provider=evaluator
    )

    assert outcome.verdict is RunVerdict.QUARANTINED
    assert _shows(metrics) == ["quarantined"]
    assert _value(metrics, "lawc_health_last_good_run_timestamp_seconds") == last_good
    assert _value(metrics, "lawc_health_quarantines_total", check="provider_error") == 1


async def test_a_hook_that_raises_counts_the_quarantine_once_and_no_actions(
    run_env: RunEnvironment, toy: RegisteredSource, add_run: "AddRun", monday: datetime
) -> None:
    # The evaluator found the run quarantined (it failed), then the hook raised: the
    # stored reason is the hook's failure, so that is the one cause counted, and the
    # decision the hook could not take counts no actions.
    metrics = HealthMetrics(CollectorRegistry())
    run_id = await add_run(started_at=monday, status=RunStatus.FAILED, verdict=None)
    evaluator = HealthEvaluator(metrics=metrics, on_triage=_broken)
    outcome = await publish_run(
        run_env.session_factory, run_id, config=toy.config, provider=evaluator
    )

    assert outcome.verdict is RunVerdict.QUARANTINED
    assert "the incident store is down" in outcome.reason
    assert _shows(metrics) == ["quarantined"]
    assert _value(metrics, "lawc_health_quarantines_total", check="provider_error") == 1
    assert _value(metrics, "lawc_health_quarantines_total", check="completion") is None
    assert _value(metrics, "lawc_health_triage_actions_total", action="quarantine") is None
    # What the evaluator measured is still shown: the run's volume.
    assert _value(metrics, "lawc_health_run_documents") == 100


async def test_a_publish_that_fails_after_judging_moves_no_gauge(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    add_run: "AddRun",
    monday: datetime,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def lost(*args: object, **kwargs: object) -> None:
        raise ConnectionError("the database went away")

    monkeypatch.setattr(publish_module, "_record", lost)
    metrics = HealthMetrics(CollectorRegistry())
    run_id = await add_run(started_at=monday, verdict=None)
    with pytest.raises(ConnectionError):
        await publish_run(
            run_env.session_factory,
            run_id,
            config=toy.config,
            provider=HealthEvaluator(metrics=metrics),
        )
    assert _shows(metrics) == []
    for name in (
        "lawc_health_last_run_timestamp_seconds",
        "lawc_health_last_good_run_timestamp_seconds",
        "lawc_health_run_documents",
        "lawc_health_run_changes",
    ):
        assert _value(metrics, name) is None, name


def test_judgements_left_by_failed_transactions_are_bounded(
    make_review: "MakeReview", monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(health_evaluator, "PENDING_LIMIT", 2)
    metrics = HealthMetrics(CollectorRegistry())
    evaluator = HealthEvaluator(metrics=metrics)
    baseline = Baseline(volumes=(100, 98, 102, 100), weekday=0)
    for run_id, volume in ((1, 10), (2, 20), (3, 30)):
        review = make_review(volume=volume)
        review = replace(review, run=replace(review.run, id=run_id))
        assessment = assess(review, baseline)
        evaluator._keep(Judgement(review, assessment, triage(assessment, review), None))

    # Run 1's judgement was dropped to make room: recording it measures nothing.
    outcome = PublishOutcome(
        run_id=1,
        source_key="toy_source",
        verdict=RunVerdict.QUARANTINED,
        reason="stored",
        published=False,
        changes=ChangeSummary(),
        events=0,
    )
    evaluator.record_outcome(outcome, finished_at=None)
    assert _value(metrics, "lawc_health_run_documents") is None
    evaluator.record_outcome(replace(outcome, run_id=3), finished_at=None)
    assert _value(metrics, "lawc_health_run_documents") == 30

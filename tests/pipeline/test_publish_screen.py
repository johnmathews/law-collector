"""A run rejected on its own statistics is never applied (issue #82).

Before, every staged item was written and then rolled back. A rolled-back insert still
extends its table, so `provision_version` staying at 0 bytes shows that nothing was
written, not only that nothing was kept.
"""

from collections.abc import Coroutine
from typing import TYPE_CHECKING, Any

import pytest
from prometheus_client import CollectorRegistry
from sqlalchemy import text, update

from lawc.db.models import Run, RunStatus, RunVerdict, Work
from lawc.db.models.staging import StagedItem, StagedItemKind
from lawc.health import Check, HealthEvaluator, HealthMetrics, TriageDecision
from lawc.pipeline import DefaultVerdictProvider, Verdict, publish_run
from lawc.pipeline.verdicts import RunReview, RunScreening

if TYPE_CHECKING:
    from tests.pipeline.conftest import FixedVerdict, PipelineHarness

DRIFT = {"schema_drift": {"undeclared": {"toy-3": 2}}}


async def _run(
    harness: "PipelineHarness",
    stats: dict[str, Any],
    *,
    status: RunStatus = RunStatus.SUCCEEDED,
    fetched: int = 2,
    discovered: int = 2,
) -> int:
    """A finished run of two staged documents with these statistics."""
    run_id = await harness.run(harness.document("A"), harness.document("B"), status=status)
    async with harness.env.session_factory.begin() as session:
        await session.execute(
            update(Run)
            .where(Run.id == run_id)
            .values(
                stats={"route": "changes", **stats},
                fetched_count=fetched,
                discovered_count=discovered,
            )
        )
    return run_id


async def _provision_bytes(harness: "PipelineHarness") -> int:
    async with harness.env.session_factory() as session:
        size = await session.scalar(text("SELECT pg_relation_size('provision_version')"))
    assert size is not None
    return int(size)


def _evaluator(decisions: list[TriageDecision] | None = None) -> HealthEvaluator:
    async def collect(decision: TriageDecision) -> None:
        if decisions is not None:
            decisions.append(decision)

    return HealthEvaluator(metrics=HealthMetrics(CollectorRegistry()), on_triage=collect)


def _metric(provider: HealthEvaluator, name: str, **labels: str) -> float | None:
    return provider.metrics.registry.get_sample_value(name, {"source": "toy_source", **labels})


@pytest.mark.parametrize(
    ("check", "arguments", "verdict", "reason"),
    [
        (
            Check.BLOCKED,
            {"stats": {"fetch_outcomes": {"blocked": 1}}},
            RunVerdict.BLOCKED,
            "the source refused 1 request",
        ),
        (
            Check.COMPLETION,
            {"stats": {}, "status": RunStatus.FAILED},
            RunVerdict.QUARANTINED,
            "before discovery finished",
        ),
        (Check.SCHEMA_DRIFT, {"stats": DRIFT}, RunVerdict.QUARANTINED, "toy-3 (2)"),
        (
            Check.PARSE_FAILURES,
            {"stats": {"failures": {"parse": 1}}},
            RunVerdict.QUARANTINED,
            "1 of 2 fetched documents failed to parse",
        ),
        (
            Check.NULL_RATE,
            {"stats": {"required_fields": {"provisions.text": {"blank": 2, "total": 2}}}},
            RunVerdict.QUARANTINED,
            "provisions.text is blank in 2 of 2 values",
        ),
        (
            Check.FETCH_FAILURES,
            {"stats": {"failures": {"fetch": 2}}},
            RunVerdict.QUARANTINED,
            "2 of 4 documents could not be fetched",
        ),
    ],
    ids=lambda value: value.value if isinstance(value, Check) else "",
)
async def test_a_run_rejected_on_its_statistics_writes_none_of_its_documents(
    harness: "PipelineHarness",
    check: Check,
    arguments: dict[str, Any],
    verdict: RunVerdict,
    reason: str,
) -> None:
    decisions: list[TriageDecision] = []
    evaluator = _evaluator(decisions)
    run_id = await _run(harness, **arguments)
    outcome = await harness.publish(run_id, evaluator)

    assert (outcome.verdict, outcome.published) == (verdict, False)
    assert reason in outcome.reason
    assert await _provision_bytes(harness) == 0
    assert await harness.count(Work) == 0
    assert await harness.events() == []
    assert await harness.count(StagedItem) == 2  # the raw data stays staged

    run = await harness.the_run(run_id)
    assert (run.verdict, run.verdict_reason, run.changed_count) == (verdict, outcome.reason, 0)
    assert run.stats["publish"]["computed"] is False
    assert run.stats["publish"]["documents"] == 0

    (decision,) = decisions  # triaged once
    assert decision.checks == (check,)
    assert _metric(evaluator, "lawc_health_run_verdict", verdict=verdict.value) == 1
    counted = _metric(evaluator, "lawc_health_quarantines_total", check=check.value)
    assert counted == (1 if verdict is RunVerdict.QUARANTINED else None)


async def test_a_low_volume_is_rejected_before_anything_is_applied(
    harness: "PipelineHarness",
) -> None:
    health = harness.source.config.health.model_copy(update={"volume_min": 50})
    config = harness.source.config.model_copy(update={"health": health})
    run_id = await _run(harness, {})
    outcome = await publish_run(
        harness.env.session_factory, run_id, config=config, provider=_evaluator()
    )
    assert outcome.verdict is RunVerdict.QUARANTINED
    assert "volume 2 is below toy_source's volume_min of 50" in outcome.reason
    assert await _provision_bytes(harness) == 0


async def test_an_unverified_run_is_held_with_its_change_summary(
    harness: "PipelineHarness",
) -> None:
    run_id = await _run(harness, {"unverified": 2})
    decisions: list[TriageDecision] = []
    outcome = await harness.publish(run_id, _evaluator(decisions))
    assert outcome.verdict is RunVerdict.HELD
    publish = (await harness.the_run(run_id)).stats["publish"]
    assert (publish["computed"], publish["documents"], publish["new_works"]) == (True, 2, 2)
    assert len(decisions) == 1


async def test_a_healthy_run_is_triaged_once_and_published(harness: "PipelineHarness") -> None:
    decisions: list[TriageDecision] = []
    outcome = await harness.publish(await _run(harness, {}), _evaluator(decisions))
    assert outcome.published
    assert len(decisions) == 1
    assert (await harness.the_run(outcome.run_id)).stats["publish"]["computed"] is True


async def test_a_failed_health_check_wins_over_an_item_that_cannot_be_applied(
    harness: "PipelineHarness",
) -> None:
    run_id = await _run(harness, DRIFT)
    raw, _ = harness.document("A")
    async with harness.env.session_factory.begin() as session:
        session.add(
            StagedItem(
                run_id=run_id,
                kind=StagedItemKind.DOCUMENT,
                native_id="C",
                raw_sha256=raw.sha256,
                ref={"native_id": "C", "url": "https://toy.example.test/docs/C.json"},
                document={"work": {"native_id": "C"}},  # not a NormalizedDocument
            )
        )
    outcome = await harness.publish(run_id, _evaluator())
    assert outcome.verdict is RunVerdict.QUARANTINED
    assert outcome.reason.startswith("health checks failed: documents declare schema versions")


async def test_the_changes_gauge_drops_a_run_whose_changes_were_not_worked_out(
    harness: "PipelineHarness",
) -> None:
    evaluator = _evaluator()
    await harness.publish(await _run(harness, {}), evaluator)
    assert _metric(evaluator, "lawc_health_run_changes") == 0  # new works change nothing
    await harness.publish(await _run(harness, DRIFT), evaluator)
    assert _metric(evaluator, "lawc_health_run_changes") is None
    assert _metric(evaluator, "lawc_health_run_documents") == 2


async def test_w6s_own_provider_screens_a_failed_run(harness: "PipelineHarness") -> None:
    run_id = await _run(harness, {}, status=RunStatus.FAILED)
    outcome = await harness.publish(run_id, DefaultVerdictProvider())
    assert outcome.verdict is RunVerdict.QUARANTINED
    assert await _provision_bytes(harness) == 0


async def test_a_provider_without_screening_is_asked_after_the_apply(
    harness: "PipelineHarness", fixed_verdict: "type[FixedVerdict]"
) -> None:
    provider = fixed_verdict(RunVerdict.QUARANTINED)
    outcome = await harness.publish_items(harness.document("A"), provider=provider)
    assert outcome.changes.computed
    assert provider.reviews[0].changes.new_works == 1


async def test_a_screening_that_raises_in_the_database_quarantines_the_run(
    harness: "PipelineHarness",
) -> None:
    class Broken:
        async def screen(self, screening: RunScreening) -> Verdict | None:
            await screening.session.execute(text("SELECT 1 / 0"))
            return None

        async def judge(self, review: RunReview) -> Verdict:
            raise AssertionError("not asked")

    outcome = await harness.publish(await _run(harness, {}), Broken())
    assert outcome.verdict is RunVerdict.QUARANTINED
    assert "division by zero" in outcome.reason
    assert (await harness.the_run(outcome.run_id)).verdict is RunVerdict.QUARANTINED
    assert await _provision_bytes(harness) == 0


@pytest.mark.parametrize("verdict", [RunVerdict.PUBLISHABLE, RunVerdict.HELD])
async def test_screening_can_only_reject(harness: "PipelineHarness", verdict: RunVerdict) -> None:
    class Eager:
        async def screen(self, screening: RunScreening) -> Verdict | None:
            return Verdict(verdict, "too early")

        async def judge(self, review: RunReview) -> Verdict:
            raise AssertionError("not asked")

    outcome = await harness.publish(await _run(harness, {}), Eager())
    assert outcome.verdict is RunVerdict.QUARANTINED
    assert "only reject" in outcome.reason


async def test_a_judge_that_raises_when_called_quarantines_the_run(
    harness: "PipelineHarness",
) -> None:
    class NotAsync:
        def judge(self, review: RunReview) -> Coroutine[Any, Any, Verdict]:
            raise RuntimeError("broken before it is awaited")

    outcome = await harness.publish(await _run(harness, {}), NotAsync())
    assert outcome.verdict is RunVerdict.QUARANTINED
    assert "broken before it is awaited" in outcome.reason
    assert (await harness.the_run(outcome.run_id)).verdict is RunVerdict.QUARANTINED

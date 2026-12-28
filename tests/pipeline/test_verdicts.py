"""The verdict seam: W6's own rules, their composition, and the default provider.

These are pure: no database. The default provider is W10's health evaluator, which
composes `completion_rule` and `hold_rule` with its own checks (tests/health).
"""

from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.collectors.registry import RegisteredSource
from lawc.db.models import RunKind, RunStatus, RunVerdict
from lawc.pipeline import (
    ChangeSummary,
    DefaultVerdictProvider,
    RulesVerdictProvider,
    Verdict,
    VerdictProvider,
    completion_rule,
    default_verdict_provider,
    first_verdict,
    hold_rule,
)
from lawc.pipeline.verdicts import CORRECTS, RunFacts, RunReview


def _review(
    toy: RegisteredSource,
    *,
    status: RunStatus = RunStatus.SUCCEEDED,
    error: str | None = None,
    stats: dict[str, Any] | None = None,
    **changes: Any,
) -> RunReview:
    run = RunFacts(
        id=7,
        source_id=1,
        source_key="toy_source",
        kind=RunKind.SCHEDULED,
        status=status,
        error=error,
        discovered_count=10,
        fetched_count=10,
        parsed_count=10,
        failed_count=0,
        stats=stats or {},
    )
    summary = ChangeSummary()
    for name, value in changes.items():
        setattr(summary, name, value)
    for work_id in range(1, changes.get("changed", 0) + 1):
        summary.mark_changed(work_id)
    return RunReview(run=run, config=toy.config, changes=summary, session=cast(AsyncSession, None))


def test_the_changed_share_counts_each_published_work_once() -> None:
    # Two changed documents and a withdrawal touch works 1, 2 and 3; work 1 twice (two
    # languages). The share is over the source's 10 published works, not the run's items.
    summary = ChangeSummary(documents=8, changed=3, withdrawals=2, withdrawn=1, published_works=10)
    for work_id in (1, 1, 2, 3):
        summary.mark_changed(work_id)
    assert summary.changed_works == 3
    assert summary.changed_share == pytest.approx(0.3)
    assert summary.as_json()["changed_share"] == pytest.approx(0.3)
    assert summary.as_json()["changed_works"] == 3
    assert "changed_work_ids" not in summary.as_json()
    assert ChangeSummary().changed_share == 0.0


def test_a_run_that_did_not_succeed_is_quarantined(toy: RegisteredSource) -> None:
    verdict = completion_rule(_review(toy, status=RunStatus.FAILED, error="HTTPError: 500"))
    assert verdict is not None
    assert verdict.verdict is RunVerdict.QUARANTINED
    assert "failed" in verdict.reason and "HTTPError: 500" in verdict.reason
    assert completion_rule(_review(toy)) is None


def test_a_run_above_the_change_threshold_is_held(toy: RegisteredSource) -> None:
    # The toy source's threshold is 0.5.
    verdict = hold_rule(_review(toy, published_works=10, documents=6, changed=6))
    assert verdict is not None
    assert verdict.verdict is RunVerdict.HELD
    assert (
        "6 of 10 published works" in verdict.reason
        and "60%" in verdict.reason
        and "50%" in verdict.reason
    )
    assert "lawc release 7" in verdict.reason


def test_a_correction_of_published_documents_is_always_held(toy: RegisteredSource) -> None:
    stats = {CORRECTS: {"kept_in": {"a.en": ["title"]}}}
    review = _review(toy, published_works=1000, documents=1, changed=1, stats=stats)
    verdict = hold_rule(review)
    assert verdict is not None
    assert verdict.verdict is RunVerdict.HELD
    assert "1 of 1000 published works" in verdict.reason
    assert "; 0 of 10 documents could not be read" in verdict.reason
    assert "1 read differently in a field other than the text" in verdict.reason
    assert "always held" in verdict.reason and "lawc release 7" in verdict.reason


def test_a_run_at_the_threshold_is_not_held(toy: RegisteredSource) -> None:
    assert hold_rule(_review(toy, published_works=10, documents=5, changed=5)) is None
    assert hold_rule(_review(toy)) is None


def test_new_works_do_not_count_as_changes(toy: RegisteredSource) -> None:
    assert hold_rule(_review(toy, documents=10, new_works=10)) is None


async def test_the_default_provider_applies_completion_before_hold(toy: RegisteredSource) -> None:
    provider = DefaultVerdictProvider()
    failed = await provider.judge(
        _review(
            toy,
            status=RunStatus.CANCELLED,
            error="cancelled",
            published_works=4,
            documents=4,
            changed=4,
        )
    )
    assert failed.verdict is RunVerdict.QUARANTINED
    held = await provider.judge(_review(toy, published_works=4, documents=4, changed=4))
    assert held.verdict is RunVerdict.HELD
    fine = await provider.judge(_review(toy, published_works=4, documents=1, changed=1))
    assert fine.verdict is RunVerdict.PUBLISHABLE
    assert "1 of 4" in fine.reason


async def test_rules_compose_and_the_first_verdict_wins(toy: RegisteredSource) -> None:
    def blocked(review: RunReview) -> Verdict | None:
        return Verdict(RunVerdict.BLOCKED, "the source sent a WAF challenge")

    review = _review(toy, published_works=4, documents=4, changed=4)
    assert first_verdict(review, hold_rule, blocked) == hold_rule(review)
    provider = RulesVerdictProvider(blocked, hold_rule)
    assert (await provider.judge(review)).verdict is RunVerdict.BLOCKED
    assert first_verdict(_review(toy), hold_rule) is None


def test_the_default_provider_is_the_health_evaluator() -> None:
    from lawc.health import HealthEvaluator, HealthThresholds

    provider: VerdictProvider = default_verdict_provider()
    assert isinstance(provider, HealthEvaluator)
    assert isinstance(provider, VerdictProvider)
    assert provider.thresholds == HealthThresholds()
    assert default_verdict_provider() is not provider  # one per call, as before


@pytest.mark.parametrize(
    ("status", "changed", "expected"),
    [
        (RunStatus.SUCCEEDED, 1, RunVerdict.PUBLISHABLE),
        (RunStatus.SUCCEEDED, 4, RunVerdict.HELD),
        (RunStatus.FAILED, 4, RunVerdict.QUARANTINED),
    ],
)
def test_the_health_evaluator_keeps_w6s_rules(
    toy: RegisteredSource, status: RunStatus, changed: int, expected: RunVerdict
) -> None:
    from lawc.health import Baseline, assess

    # The same reviews as DefaultVerdictProvider's test: W6's verdicts, word for word.
    review = _review(
        toy,
        status=status,
        error=None if status is RunStatus.SUCCEEDED else "HTTPError: 500",
        published_works=4,
        documents=4,
        changed=changed,
    )
    verdict = assess(review, Baseline(volumes=())).verdict
    assert verdict.verdict is expected
    w6 = completion_rule(review) or hold_rule(review)
    if w6 is not None:
        assert verdict == w6

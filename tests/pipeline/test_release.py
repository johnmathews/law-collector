"""Releasing a held run: it publishes against the state current at release, once."""

from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select

from lawc.collectors.base import DocRef, NormalizedDocument, RawSnapshot
from lawc.db.models import ChangeKind, Expression, RunStatus, RunVerdict, Tombstone, Work
from lawc.db.models.staging import StagedItem, StagedItemKind
from lawc.db.repository import Repository
from lawc.pipeline import PublishFailedError, ReleaseRefusedError, release_run

if TYPE_CHECKING:
    from tests.pipeline.conftest import FixedVerdict, PipelineHarness

ART1 = ("1", None, "De minister stelt regels over de inrichting van het register.")
ART2 = ("1", None, "De minister stelt nadere regels over het register en de toegang.")
ART3 = ("1", None, "De minister stelt regels over de inrichting van het openbaar register.")


async def _held(
    harness: "PipelineHarness",
    fixed_verdict: "type[FixedVerdict]",
    *items: tuple[RawSnapshot, NormalizedDocument] | DocRef,
    staged_at: datetime | None = None,
) -> int:
    when = {} if staged_at is None else {"staged_at": staged_at}
    outcome = await harness.publish_items(
        *items, provider=fixed_verdict(RunVerdict.HELD, "6 of 10 documents changed"), **when
    )
    assert outcome.verdict is RunVerdict.HELD
    return outcome.run_id


async def test_a_held_run_is_published_by_release(
    harness: "PipelineHarness", fixed_verdict: "type[FixedVerdict]"
) -> None:
    run_id = await _held(harness, fixed_verdict, harness.document("A"), harness.document("B"))
    assert await harness.count(Work) == 0

    outcome = await release_run(harness.env.session_factory, run_id, reason="checked by hand")

    assert (outcome.verdict, outcome.published, outcome.events) == (RunVerdict.PUBLISHABLE, True, 2)
    assert [event.kind for event in await harness.events()] == [ChangeKind.ADDED] * 2
    assert all(event.run_id == run_id for event in await harness.events())
    run = await harness.the_run(run_id)
    assert run.verdict is RunVerdict.PUBLISHABLE
    assert run.verdict_reason is not None
    assert "checked by hand" in run.verdict_reason
    assert "6 of 10 documents changed" in run.verdict_reason
    assert run.stats["publish"]["new_works"] == 2


async def test_release_diffs_against_the_state_current_at_release(
    harness: "PipelineHarness", fixed_verdict: "type[FixedVerdict]"
) -> None:
    await harness.publish_items(harness.document("A", version="A@1", articles=(ART1,)))
    # Held: a new version of A, judged against ART1.
    held = await _held(
        harness,
        fixed_verdict,
        harness.document(
            "A",
            version="A@2",
            valid_from="2027-01-01",
            articles=(ART2,),
            retrieved_at=harness.later,
        ),
    )
    # Meanwhile another run corrects version 1 to ART3 and publishes.
    await harness.publish_items(
        harness.document("A", version="A@1", articles=(ART3,), retrieved_at=harness.later)
    )
    before = await harness.events()
    correction = before[-1]
    assert correction.details["correction"] is True

    await release_run(harness.env.session_factory, held)

    [event] = await harness.events(after=before[-1].id)
    assert event.kind is ChangeKind.MODIFIED
    # Compared with ART3, the text current at release, not ART1.
    assert event.previous_provision_version_id == correction.provision_version_id


async def test_release_skips_what_a_newer_run_already_superseded(
    harness: "PipelineHarness", fixed_verdict: "type[FixedVerdict]"
) -> None:
    await harness.publish_items(harness.document("A", version="A@1", articles=(ART1,)))
    held = await _held(
        harness, fixed_verdict, harness.document("A", version="A@1", articles=(ART2,))
    )
    await harness.publish_items(
        harness.document("A", version="A@1", articles=(ART3,), retrieved_at=harness.later)
    )
    before = await harness.events()
    outcome = await release_run(harness.env.session_factory, held)
    assert outcome.changes.stale == 1
    assert await harness.events() == before


PORTAL_TEXT = "HTTP 500\n`lawc run other_source`\x1b[2K"


def _command_comes_first(message: str, command: str) -> None:
    """The source's words cannot pose as the command to copy."""
    assert message.isprintable(), "one line, no control characters"
    assert 0 <= message.index(command) < message.index("HTTP 500")


async def test_release_refuses_a_run_that_is_not_held(
    harness: "PipelineHarness", fixed_verdict: "type[FixedVerdict]"
) -> None:
    factory = harness.env.session_factory
    with pytest.raises(ReleaseRefusedError, match="no run with id 999"):
        await release_run(factory, 999)

    published = await harness.publish_items(harness.document("A"))
    with pytest.raises(ReleaseRefusedError, match="already published"):
        await release_run(factory, published.run_id)

    quarantined = await harness.publish_items(
        harness.document("B"), provider=fixed_verdict(RunVerdict.QUARANTINED, PORTAL_TEXT)
    )
    with pytest.raises(ReleaseRefusedError, match="it is quarantined") as refused:
        await release_run(factory, quarantined.run_id)
    _command_comes_first(str(refused.value), "`lawc run toy_source`")

    running = await harness.run(harness.document("C"), status=RunStatus.RUNNING)
    with pytest.raises(ReleaseRefusedError, match="still running"):
        await release_run(factory, running)

    unjudged = await harness.run(harness.document("D"))
    with pytest.raises(ReleaseRefusedError, match="never judged"):
        await release_run(factory, unjudged)

    blocked = await harness.publish_items(
        harness.document("E"), provider=fixed_verdict(RunVerdict.BLOCKED, PORTAL_TEXT)
    )
    with pytest.raises(ReleaseRefusedError, match="it is blocked") as refused:
        await release_run(factory, blocked.run_id)
    _command_comes_first(str(refused.value), "`lawc run toy_source`")
    assert "`lawc rates` shows" in str(refused.value), "a closed portal does not open by itself"


def test_a_failed_release_names_its_command_before_the_cause() -> None:
    failed = PublishFailedError(7, PORTAL_TEXT)
    _command_comes_first(str(failed), "`lawc release 7`")
    assert failed.why == PORTAL_TEXT


async def test_a_release_that_cannot_publish_leaves_the_run_held(
    harness: "PipelineHarness", fixed_verdict: "type[FixedVerdict]"
) -> None:
    good = harness.document("A")
    run_id = await _held(harness, fixed_verdict, good)
    async with harness.env.session_factory.begin() as session:
        session.add(
            StagedItem(
                run_id=run_id,
                kind=StagedItemKind.DOCUMENT,
                native_id="B",
                raw_sha256=good[0].sha256,
                ref={"native_id": "B", "url": "https://toy.example.test/docs/B.json"},
                document={"broken": True},
            )
        )
    with pytest.raises(PublishFailedError, match="stays held") as failed:
        await release_run(harness.env.session_factory, run_id)
    assert "B" in str(failed.value)
    run = await harness.the_run(run_id)
    assert run.verdict is RunVerdict.HELD
    assert await harness.count(Work) == 0
    assert await harness.events() == []


async def test_a_run_can_be_released_only_once(
    harness: "PipelineHarness", fixed_verdict: "type[FixedVerdict]"
) -> None:
    run_id = await _held(harness, fixed_verdict, harness.document("A"))
    await release_run(harness.env.session_factory, run_id)
    with pytest.raises(ReleaseRefusedError, match="already published"):
        await release_run(harness.env.session_factory, run_id)
    assert len(await harness.events()) == 1


# --- second review (W6): a release never undoes a newer observation ------------------ #


async def test_a_stale_copy_never_changes_the_work(
    harness: "PipelineHarness", fixed_verdict: "type[FixedVerdict]"
) -> None:
    await harness.publish_items(harness.document("A", version="A@1"))
    held = await _held(
        harness,
        fixed_verdict,
        harness.document(
            "A", version="A@1", type="decree", retrieved_at=harness.now + timedelta(hours=1)
        ),
    )
    await harness.publish_items(
        harness.document("A", version="A@1", type="regulation", retrieved_at=harness.later)
    )
    outcome = await release_run(harness.env.session_factory, held)
    assert outcome.changes.stale == 1
    work = await harness.work("A")
    assert work.type == "regulation"


async def test_release_skips_a_version_a_newer_observation_superseded(
    harness: "PipelineHarness", fixed_verdict: "type[FixedVerdict]"
) -> None:
    await harness.publish_items(harness.document("A", version="A@1", articles=(ART1,)))
    held = await _held(
        harness,
        fixed_verdict,
        harness.document(
            "A",
            version="A@2",
            valid_from="2027-01-01",
            articles=(ART2,),
            retrieved_at=harness.now + timedelta(hours=1),
        ),
    )
    # A newer version with the same start publishes meanwhile.
    await harness.publish_items(
        harness.document(
            "A",
            version="A@3",
            valid_from="2027-01-01",
            articles=(ART3,),
            retrieved_at=harness.later,
        )
    )
    before = await harness.events()
    outcome = await release_run(harness.env.session_factory, held)
    assert await harness.events() == before  # no reverse diff A@3 -> A@2
    assert outcome.changes.stale == 1


async def test_a_released_withdrawal_yields_to_a_newer_observation(
    harness: "PipelineHarness", fixed_verdict: "type[FixedVerdict]"
) -> None:
    await harness.publish_items(harness.document("A", articles=(ART1,)))
    # The source withdrew A an hour later; the run is held for review.
    held = await _held(
        harness, fixed_verdict, harness.withdrawal("A"), staged_at=harness.now + timedelta(hours=1)
    )
    # The next day the source serves A again, unchanged.
    await harness.publish_items(harness.document("A", articles=(ART1,), retrieved_at=harness.later))
    before = await harness.events()
    outcome = await release_run(harness.env.session_factory, held)
    assert await harness.events() == before
    assert await harness.count(Tombstone) == 0
    assert outcome.changes.superseded_withdrawals == 1
    assert outcome.changes.withdrawn == 0
    work = await harness.work("A")
    async with harness.env.session_factory() as session:
        assert await Repository(session).get_work(work.id) is not None


async def test_a_released_expression_withdrawal_yields_to_a_newer_observation(
    harness: "PipelineHarness", fixed_verdict: "type[FixedVerdict]"
) -> None:
    await harness.publish_items(harness.document("A", version="A@1", articles=(ART1,)))
    held = await _held(
        harness,
        fixed_verdict,
        harness.withdrawal("A", expression_native_id="A@1"),
        staged_at=harness.now + timedelta(hours=1),
    )
    await harness.publish_items(
        harness.document("A", version="A@1", articles=(ART2,), retrieved_at=harness.later)
    )
    outcome = await release_run(harness.env.session_factory, held)
    async with harness.env.session_factory() as session:
        assert await session.scalar(select(Tombstone.id)) is None
        assert await session.scalar(select(Expression.native_id)) == "A@1"
    assert outcome.changes.superseded_withdrawals == 1

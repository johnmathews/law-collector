"""W6's four acceptance criteria, end to end: toy API -> run_source -> staging -> verdict
-> publish, on a private Postgres database.

1. A metadata-only re-ingest (same text, new source timestamp) emits zero change events.
2. A renumbered article is reported as `renumbered`, not as a removal plus an addition.
3. A quarantined run emits zero change events and leaves `as_of` reads unchanged.
4. A tombstone removes the item from reads and emits exactly one `withdrawn` event.

Every run here uses the default verdict provider unless the test stands in for W10.
"""

import hashlib
from datetime import date
from typing import TYPE_CHECKING, Any

from sqlalchemy import select

from lawc.collectors.registry import RegisteredSource
from lawc.db.models import (
    ChangeKind,
    Expression,
    ExpressionProvision,
    ProvisionVersion,
    RunVerdict,
    Tombstone,
)
from lawc.db.models.staging import StagedItem
from lawc.db.repository import Repository
from lawc.pipeline import PipelineOutcome, VerdictProvider, run_pipeline
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.pipeline.conftest import FixedVerdict, PipelineHarness, ToyBody
    from tests.runs.conftest import ToyApi

ART1 = ("1", "Toepassing", "Deze wet is van toepassing op alle registers.")
ART2 = ("2", None, "De minister stelt regels over de inrichting van het register.")
ART3 = ("3", None, "Een besluit wordt bekendgemaakt in de Staatscourant binnen twee weken.")


async def _run(
    env: RunEnvironment, toy: RegisteredSource, verdicts: VerdictProvider | None = None
) -> PipelineOutcome:
    outcome = await run_pipeline(env, toy, verdicts=verdicts)
    assert outcome.run.status == "succeeded", outcome.run.error
    assert outcome.publish is not None
    return outcome


def _feed(api: "ToyApi", *documents: tuple[str, bytes]) -> None:
    """Make the toy feed list exactly these documents."""
    api.items.clear()
    for native_id, body in documents:
        api.add(native_id, body)


# --- 1. metadata-only re-ingest ---------------------------------------------------- #


async def test_a_metadata_only_reingest_emits_zero_change_events(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    harness: "PipelineHarness",
    toy_body: "ToyBody",
) -> None:
    articles = (ART1, ART2)
    _feed(toy_api, ("A", toy_body("A", version="A@1", articles=articles)))
    first = await _run(run_env, toy)
    assert first.publish is not None and first.publish.verdict is RunVerdict.PUBLISHABLE
    events = await harness.events()
    assert [event.kind for event in events] == [ChangeKind.ADDED]  # a new work
    versions, links = (
        await harness.count(ProvisionVersion),
        await harness.count(ExpressionProvision),
    )

    # The source touched the record: a new modification timestamp and a closed validity,
    # with the very same article text (F4, F14).
    touched = toy_body(
        "A",
        version="A@1",
        articles=articles,
        modified="2026-12-15T06:00:00Z",
        valid_to="2027-01-01",
    )
    _feed(toy_api, ("A", touched))
    second = await _run(run_env, toy)

    assert second.publish is not None
    assert second.publish.verdict is RunVerdict.PUBLISHABLE
    assert await harness.events(after=events[-1].id) == []
    assert second.publish.changes.metadata_updates == 1
    assert second.publish.changes.changed == 0
    # No new expression, provision version or link; the expression was updated in place.
    assert await harness.count(Expression) == 1
    assert await harness.count(ProvisionVersion) == versions
    assert await harness.count(ExpressionProvision) == links
    async with run_env.session_factory() as session:
        expression = await session.scalar(select(Expression))
    assert expression is not None
    assert expression.valid_to == date(2027, 1, 1)
    assert expression.run_id == second.run.run_id
    assert expression.raw_sha256 == hashlib.sha256(touched).hexdigest()  # provenance follows


async def test_a_byte_identical_refetch_emits_zero_change_events(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    harness: "PipelineHarness",
    toy_body: "ToyBody",
) -> None:
    _feed(toy_api, ("A", toy_body("A", articles=(ART1, ART2))))
    await _run(run_env, toy)
    before = await harness.events()
    second = await _run(run_env, toy)  # same bytes, a later retrieval time
    assert second.publish is not None
    assert second.publish.verdict is RunVerdict.PUBLISHABLE
    assert await harness.events() == before
    assert await harness.count(Expression) == 1


# --- 2. renumbering ------------------------------------------------------------------ #


async def test_a_renumbered_article_is_reported_as_renumbered(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    harness: "PipelineHarness",
    toy_body: "ToyBody",
) -> None:
    others = [("B", toy_body("B")), ("C", toy_body("C"))]
    _feed(toy_api, ("A", toy_body("A", version="A@1", articles=(ART1, ART2, ART3))), *others)
    await _run(run_env, toy)
    published = await harness.events()

    # The next consolidation moves article 3 to article 4; nothing else changes. B and C
    # come again unchanged, so one changed document in three stays under the hold rule.
    moved = ("4", None, ART3[2])
    _feed(
        toy_api,
        ("A", toy_body("A", version="A@2", valid_from="2027-01-01", articles=(ART1, ART2, moved))),
        *others,
    )
    second = await _run(run_env, toy)

    assert second.publish is not None
    assert second.publish.verdict is RunVerdict.PUBLISHABLE
    [event] = await harness.events(after=published[-1].id)
    assert event.kind is ChangeKind.RENUMBERED
    assert event.details["previous_path"] == "art3"
    assert event.details["path"] == "art4"
    assert event.details["text_changed"] is False
    assert event.previous_expression_id is not None
    assert event.expression_id != event.previous_expression_id
    # The article under its new path continues the old path's last version.
    async with run_env.session_factory() as session:
        version = await session.get(ProvisionVersion, event.provision_version_id)
        previous = await session.get(ProvisionVersion, event.previous_provision_version_id)
    assert version is not None and previous is not None
    assert version.predecessor_id == previous.id
    assert version.provision_id != previous.provision_id
    assert (version.text, version.number) == (ART3[2], "4")


# --- 3. quarantine -------------------------------------------------------------------- #


async def _reads(env: RunEnvironment, work_id: int) -> dict[str, Any]:
    """Everything a client could read about the work, as plain values."""
    async with env.session_factory() as session:
        repo = Repository(session)
        expression = await repo.expression_as_of(work_id, date(2026, 6, 1), "nl")
        later = await repo.expression_as_of(work_id, date(2030, 1, 1), "nl")
        return {
            "work": await repo.get_work(work_id) is not None,
            "as_of": None if expression is None else (expression.id, expression.valid_to),
            "as_of_later": None if later is None else later.id,
            "provisions": [] if expression is None else await repo.provisions_of(expression.id),
            "changes": [(event.id, event.kind) for event in await repo.changes_after(0)],
            "tombstone": await repo.tombstone_for_work(work_id),
        }


async def test_a_quarantined_run_emits_nothing_and_leaves_as_of_reads_unchanged(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    harness: "PipelineHarness",
    toy_body: "ToyBody",
    fixed_verdict: "type[FixedVerdict]",
) -> None:
    _feed(toy_api, ("A", toy_body("A", version="A@1", articles=(ART1, ART2))))
    await _run(run_env, toy)
    work = await harness.work("A")
    before = await _reads(run_env, work.id)
    events = await harness.events()

    # A broken parse (every article blank, a closed validity, F4), a new work and a
    # withdrawal: W10 (stood in for here) quarantines the run.
    blank = (("1", None, ""), ("2", None, ""))
    _feed(
        toy_api,
        ("A", toy_body("A", version="A@1", articles=blank, valid_to="2026-03-01")),
        ("N", toy_body("N")),
    )
    toy_api.withdraw("A")
    w10 = fixed_verdict(RunVerdict.QUARANTINED, "null rate of provisions.text is 100%")
    second = await _run(run_env, toy, verdicts=w10)

    assert second.publish is not None
    assert second.publish.verdict is RunVerdict.QUARANTINED
    assert second.publish.published is False
    assert await harness.events() == events
    assert await _reads(run_env, work.id) == before
    run = await harness.the_run(second.run.run_id)
    assert (run.verdict, run.verdict_reason) == (RunVerdict.QUARANTINED, w10.reason)
    # The provider judged the change set the run would have published.
    [review] = w10.reviews
    assert review.changes.changed == 1 and review.changes.withdrawn == 1
    # The raw data stays staged for a reprocess.
    async with run_env.session_factory() as session:
        staged = (
            await session.scalars(select(StagedItem).where(StagedItem.run_id == run.id))
        ).all()
    assert len(staged) == 3


async def test_a_run_that_failed_is_quarantined_by_the_default_rules(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    harness: "PipelineHarness",
    toy_body: "ToyBody",
) -> None:
    _feed(toy_api, ("A", toy_body("A", articles=(ART1,))))
    await _run(run_env, toy)
    events = await harness.events()
    before = await _reads(run_env, (await harness.work("A")).id)

    # The feed breaks after one changed document was staged: discovery stops, the run fails.
    _feed(toy_api, ("A", toy_body("A", articles=(ART2,))))
    toy_api.items.append({"id": "broken", "action": "added"})  # no url: the feed is malformed
    outcome = await run_pipeline(run_env, toy)

    assert outcome.run.status == "failed"
    assert outcome.publish is not None
    assert outcome.publish.verdict is RunVerdict.QUARANTINED
    assert "failed" in outcome.publish.reason
    assert await harness.events() == events
    assert await _reads(run_env, (await harness.work("A")).id) == before


# --- 4. tombstones -------------------------------------------------------------------- #


async def test_a_tombstone_removes_the_item_from_reads_and_emits_one_withdrawn_event(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    harness: "PipelineHarness",
    toy_body: "ToyBody",
) -> None:
    others = [("B", toy_body("B")), ("C", toy_body("C"))]
    _feed(toy_api, ("A", toy_body("A", aliases={"bwb": "BWBR0000001"})), *others)
    await _run(run_env, toy)
    work = await harness.work("A")
    published = await harness.events()

    _feed(toy_api, *others)
    toy_api.withdraw("A")
    second = await _run(run_env, toy)

    assert second.publish is not None
    assert second.publish.verdict is RunVerdict.PUBLISHABLE
    [event] = await harness.events(after=published[-1].id)
    assert event.kind is ChangeKind.WITHDRAWN
    assert (event.work_id, event.expression_id, event.run_id) == (work.id, None, second.run.run_id)
    assert event.details["reason"] == "source_withdrawn"
    async with run_env.session_factory() as session:
        repo = Repository(session)
        assert await repo.get_work(work.id) is None
        assert await repo.resolve("A") == []
        assert await repo.resolve("BWBR0000001", "bwb") == []
        assert await repo.expressions_of(work.id) == []
        assert await repo.expression_as_of(work.id, date(2026, 6, 1), "nl") is None
        assert [e.kind for e in await repo.changes_after(0, work_id=work.id)] == [
            ChangeKind.WITHDRAWN
        ]
        assert (await repo.tombstone_for_identifier("A")) is not None
        assert len(await repo.resolve("B")) == 1  # the others stay

    # The source lists the withdrawal again the next day: nothing more is emitted.
    _feed(toy_api, *others)
    toy_api.withdraw("A")
    third = await _run(run_env, toy)
    assert third.publish is not None
    assert third.publish.changes.already_withdrawn == 1
    assert len(await harness.events(after=published[-1].id)) == 1
    assert await harness.count(Tombstone) == 1

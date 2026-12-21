"""A work the source withdrew and then serves again is restored (W24).

The Dutch repository replaces a publication by removing it and adding it again. When a
run reads between the two and the text answers 404, nl_op withdraws the work (W20), and
before W24 every later document of it was skipped, so the publication was never
collected again. Now a document retrieved after a `source_withdrawn` withdrawal was
staged lifts that tombstone, is applied as usual, and is announced with one `added`
event of scope `work`. An older copy is still skipped (W6), and a takedown is never
lifted by anything the source does.

The harness stages every item at `STAGED` unless told otherwise; `AFTER` is a retrieval
after that.
"""

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import delete, select, update

from lawc.db.models import ChangeKind, Expression, RunVerdict, Tombstone, TombstoneReason
from lawc.db.models.staging import StagedItem
from lawc.db.repository import Repository
from lawc.pipeline import release_run
from lawc.pipeline.publish import takedown

if TYPE_CHECKING:
    from tests.pipeline.conftest import FixedVerdict, PipelineHarness

NOW = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)  # the harness's default retrieval time
STAGED = NOW + timedelta(days=7)  # the harness's default staging time
AFTER = STAGED + timedelta(days=1)
ART1 = ("1", None, "Deze wet geldt voor iedereen.")  # the toy document's default article
ART1_NEW = ("1", None, "Deze wet geldt voor iedereen in Nederland.")


async def expressions(harness: "PipelineHarness") -> dict[str, Expression]:
    async with harness.env.session_factory() as session:
        rows = (await session.scalars(select(Expression).order_by(Expression.id))).all()
    return {row.native_id or "": row for row in rows}


async def tombstones(harness: "PipelineHarness") -> list[Tombstone]:
    async with harness.env.session_factory() as session:
        return list((await session.scalars(select(Tombstone).order_by(Tombstone.id))).all())


async def visible(harness: "PipelineHarness", native_id: str) -> list[str]:
    """The native ids of the work's expressions that `Repository` serves ([] if hidden)."""
    async with harness.env.session_factory() as session:
        repo = Repository(session)
        found = await repo.resolve(native_id)
        if not found:
            return []
        [work] = found
        assert await repo.get_work(work.id) is not None
        return [e.native_id or "" for e in await repo.expressions_of(work.id)]


async def test_a_withdrawn_work_seen_again_is_restored_with_one_added_event(
    harness: "PipelineHarness",
) -> None:
    await harness.publish_items(harness.document("A"), harness.document("B"))
    await harness.publish_items(harness.withdrawal("A"))
    assert await visible(harness, "A") == []
    published = await harness.events()
    withdrawn = published[-1]
    assert withdrawn.kind is ChangeKind.WITHDRAWN

    outcome = await harness.publish_items(harness.document("A", retrieved_at=AFTER))

    changes = outcome.changes
    assert changes.skipped_withdrawn == 0
    assert changes.unchanged == 1  # the same bytes: the stored text was right all along
    assert changes.events == {"added": 1}
    # The work was not published before the run, so it is no change to the collection.
    assert changes.changed_works == 0
    assert await tombstones(harness) == []
    assert await visible(harness, "A") == ["A@1"]

    a1 = (await expressions(harness))["A@1"]
    [event] = await harness.events(after=withdrawn.id)
    assert (event.kind, event.work_id, event.expression_id) == (
        ChangeKind.ADDED,
        a1.work_id,
        a1.id,
    )
    assert (event.previous_expression_id, event.provision_id) == (None, None)
    assert event.run_id == outcome.run_id
    assert event.details == {
        "scope": "work",
        "language": "nl",
        "valid_from": "2026-01-01",
        "expression_native_id": "A@1",
        "provisions": 1,
        "restored": True,
    }
    # The feed serves the work's history again, the withdrawal included.
    async with harness.env.session_factory() as session:
        feed = await Repository(session).changes_after(0, work_id=a1.work_id)
    assert [e.kind for e in feed] == [ChangeKind.ADDED, ChangeKind.WITHDRAWN, ChangeKind.ADDED]


async def test_a_copy_retrieved_when_the_withdrawal_was_staged_does_not_restore(
    harness: "PipelineHarness",
) -> None:
    # Strictly after, as for a superseded withdrawal: on a tie the withdrawal stands.
    await harness.publish_items(harness.document("A"))
    await harness.publish_items(harness.withdrawal("A"))
    events = await harness.events()
    outcome = await harness.publish_items(harness.document("A", retrieved_at=STAGED))
    assert outcome.changes.skipped_withdrawn == 1
    assert await harness.events() == events
    assert len(await tombstones(harness)) == 1


async def test_a_restored_work_with_new_text_is_announced_before_its_correction(
    harness: "PipelineHarness",
) -> None:
    await harness.publish_items(harness.document("A"))
    await harness.publish_items(harness.withdrawal("A"))
    withdrawn = (await harness.events())[-1]

    outcome = await harness.publish_items(
        harness.document("A", articles=(ART1_NEW,), retrieved_at=AFTER)
    )

    assert outcome.changes.corrections == 1
    assert outcome.changes.changed_works == 0
    events = await harness.events(after=withdrawn.id)
    assert [(e.kind, e.details["scope"]) for e in events] == [
        (ChangeKind.ADDED, "work"),
        (ChangeKind.MODIFIED, "provision"),
    ]
    assert events[0].details["restored"] is True
    assert events[1].details["correction"] is True
    assert await visible(harness, "A") == ["A@1"]


async def test_a_restore_in_a_new_language_has_one_added_event(
    harness: "PipelineHarness",
) -> None:
    await harness.publish_items(harness.document("A"))
    await harness.publish_items(harness.withdrawal("A"))
    withdrawn = (await harness.events())[-1]

    outcome = await harness.publish_items(
        harness.document("A", version="A@1-en", language="en", retrieved_at=AFTER)
    )

    [event] = await harness.events(after=withdrawn.id)
    assert (event.kind, event.details["scope"], event.details["language"]) == (
        ChangeKind.ADDED,
        "work",
        "en",
    )
    assert event.details["restored"] is True
    assert outcome.changes.events == {"added": 1}
    assert sorted(await visible(harness, "A")) == ["A@1", "A@1-en"]


async def test_a_newer_version_of_a_restored_work_is_diffed_after_the_restore(
    harness: "PipelineHarness",
) -> None:
    await harness.publish_items(harness.document("A"))
    await harness.publish_items(harness.withdrawal("A"))
    withdrawn = (await harness.events())[-1]

    await harness.publish_items(
        harness.document(
            "A", version="A@2", valid_from="2026-06-01", articles=(ART1_NEW,), retrieved_at=AFTER
        )
    )

    events = await harness.events(after=withdrawn.id)
    assert [(e.kind, e.details["scope"]) for e in events] == [
        (ChangeKind.ADDED, "work"),
        (ChangeKind.MODIFIED, "provision"),
    ]
    stored = await expressions(harness)
    assert events[0].expression_id == stored["A@2"].id
    assert events[1].previous_expression_id == stored["A@1"].id
    assert await visible(harness, "A") == ["A@1", "A@2"]


async def test_a_restore_survives_a_newer_copy_of_the_same_date_in_the_same_run(
    harness: "PipelineHarness",
) -> None:
    # The first copy restores the work; the second, of the same date and retrieved later,
    # makes it history. The work's `added` stays, ahead of the newer copy's changes, and
    # names the newer copy: the version current once the run is applied.
    await harness.publish_items(harness.document("A"))
    await harness.publish_items(harness.withdrawal("A"))
    withdrawn = (await harness.events())[-1]

    outcome = await harness.publish_items(
        harness.document("A", version="A@2", valid_from="2026-06-01", retrieved_at=AFTER),
        harness.document(
            "A",
            version="A@2b",
            valid_from="2026-06-01",
            articles=(ART1_NEW,),
            retrieved_at=AFTER + timedelta(hours=1),
        ),
    )

    events = await harness.events(after=withdrawn.id)
    stored = await expressions(harness)
    assert [(e.kind, e.details["scope"]) for e in events] == [
        (ChangeKind.ADDED, "work"),
        (ChangeKind.MODIFIED, "provision"),
    ]
    assert events[0].expression_id == stored["A@2b"].id
    assert events[0].details["expression_native_id"] == "A@2b"
    assert events[0].details["restored"] is True
    assert (events[1].expression_id, events[1].previous_expression_id) == (
        stored["A@2b"].id,
        stored["A@1"].id,
    )
    assert outcome.changes.events == {"added": 1, "modified": 1}


async def test_a_restore_in_a_new_language_replaced_in_the_same_run_has_one_added_event(
    harness: "PipelineHarness",
) -> None:
    await harness.publish_items(harness.document("A"))
    await harness.publish_items(harness.withdrawal("A"))
    withdrawn = (await harness.events())[-1]

    outcome = await harness.publish_items(
        harness.document("A", version="A@1-en", language="en", retrieved_at=AFTER),
        harness.document(
            "A",
            version="A@1-en-b",
            language="en",
            articles=(ART1_NEW,),
            retrieved_at=AFTER + timedelta(hours=1),
        ),
    )

    [event] = await harness.events(after=withdrawn.id)
    stored = await expressions(harness)
    assert (event.kind, event.expression_id) == (ChangeKind.ADDED, stored["A@1-en-b"].id)
    assert event.details["scope"] == "work"
    assert event.details["restored"] is True
    assert outcome.changes.events == {"added": 1}


async def test_a_restore_by_a_version_not_yet_in_force_names_that_version(
    harness: "PipelineHarness",
) -> None:
    # Nothing in the document's language is in force yet: the event names its own version.
    await harness.publish_items(harness.document("A"))
    await harness.publish_items(harness.withdrawal("A"))
    withdrawn = (await harness.events())[-1]

    await harness.publish_items(
        harness.document(
            "A", version="A@2099-en", language="en", valid_from="2099-01-01", retrieved_at=AFTER
        )
    )

    [event] = await harness.events(after=withdrawn.id)
    stored = await expressions(harness)
    assert (event.kind, event.expression_id) == (ChangeKind.ADDED, stored["A@2099-en"].id)
    assert (event.details["scope"], event.details["valid_from"]) == ("work", "2099-01-01")


async def test_a_restore_by_a_history_copy_names_the_version_in_force(
    harness: "PipelineHarness",
) -> None:
    # A backfill finds 2018 after 2024 is stored: 2018 is history, and the work comes
    # back at 2024, the version in force.
    await harness.publish_items(harness.document("A", version="A@2015", valid_from="2015-01-01"))
    await harness.publish_items(
        harness.document("A", version="A@2024", valid_from="2024-01-01", articles=(ART1_NEW,))
    )
    await harness.publish_items(harness.withdrawal("A"))
    withdrawn = (await harness.events())[-1]

    outcome = await harness.publish_items(
        harness.document("A", version="A@2018", valid_from="2018-01-01", retrieved_at=AFTER)
    )

    assert outcome.changes.historical == 1
    [event] = await harness.events(after=withdrawn.id)
    stored = await expressions(harness)
    assert (event.kind, event.expression_id) == (ChangeKind.ADDED, stored["A@2024"].id)
    assert (event.details["valid_from"], event.details["expression_native_id"]) == (
        "2024-01-01",
        "A@2024",
    )
    assert await visible(harness, "A") == ["A@2015", "A@2018", "A@2024"]


@pytest.mark.parametrize(
    ("articles", "events"),
    [((ART1,), []), ((ART1_NEW,), [ChangeKind.MODIFIED])],
    ids=["same-text", "new-text"],
)
async def test_a_withdrawal_and_a_re_add_in_one_run_cancel_out(
    harness: "PipelineHarness", articles: tuple[tuple[str, None, str]], events: list[ChangeKind]
) -> None:
    # The run stages the withdrawal, then a copy retrieved after it: the withdrawal is
    # superseded, as when the copy is staged first. Clients never saw the work go.
    await harness.publish_items(harness.document("A"), harness.document("B"))
    published = await harness.events()

    outcome = await harness.publish_items(
        harness.withdrawal("A"), harness.document("A", articles=articles, retrieved_at=AFTER)
    )

    changes = outcome.changes
    assert (changes.withdrawals, changes.withdrawn, changes.superseded_withdrawals) == (1, 0, 1)
    assert changes.skipped_withdrawn == 0
    assert "withdrawn" not in changes.events
    assert changes.changed_works == (1 if events else 0)
    assert [e.kind for e in await harness.events(after=published[-1].id)] == events
    assert await tombstones(harness) == []
    assert await visible(harness, "A") == ["A@1"]


async def test_a_held_withdrawal_released_after_a_restore_is_superseded(
    harness: "PipelineHarness", fixed_verdict: "type[FixedVerdict]"
) -> None:
    # A held run stages a second withdrawal; a later run restores the work; then the held
    # run is released. Its withdrawal is older than the copy that restored the work, so
    # re-applying it would be a false `withdrawn`: it is skipped as superseded.
    await harness.publish_items(harness.document("A"))
    await harness.publish_items(harness.withdrawal("A"))
    held = await harness.publish_items(
        harness.withdrawal("A"),
        provider=fixed_verdict(RunVerdict.HELD, "held for review"),
        staged_at=STAGED + timedelta(hours=12),
    )
    assert held.verdict is RunVerdict.HELD
    restored = await harness.publish_items(harness.document("A", retrieved_at=AFTER))
    assert restored.changes.events == {"added": 1}
    events = await harness.events()

    released = await release_run(harness.env.session_factory, held.run_id)

    assert released.verdict is RunVerdict.PUBLISHABLE
    assert (released.changes.withdrawn, released.changes.superseded_withdrawals) == (0, 1)
    assert await harness.events() == events
    assert await visible(harness, "A") == ["A@1"]


async def test_a_restore_stays_first_when_an_earlier_version_follows_in_the_same_run(
    harness: "PipelineHarness",
) -> None:
    # 2024 restores the work, then 2018 arrives: 2024's changes move after 2018's (as if
    # applied by start date), and the work's `added` stays ahead of both.
    await harness.publish_items(harness.document("A", valid_from="2015-01-01"))
    await harness.publish_items(harness.withdrawal("A"))
    withdrawn = (await harness.events())[-1]

    outcome = await harness.publish_items(
        harness.document(
            "A",
            version="A@2024",
            valid_from="2024-01-01",
            articles=(("1", None, "Tekst van 2024."),),
            retrieved_at=AFTER,
        ),
        harness.document(
            "A",
            version="A@2018",
            valid_from="2018-01-01",
            articles=(("1", None, "Tekst van 2018."),),
            retrieved_at=AFTER,
        ),
    )

    stored = await expressions(harness)
    events = await harness.events(after=withdrawn.id)
    assert [(e.kind, e.expression_id, e.previous_expression_id) for e in events] == [
        (ChangeKind.ADDED, stored["A@2024"].id, None),
        (ChangeKind.MODIFIED, stored["A@2018"].id, stored["A@1"].id),
        (ChangeKind.MODIFIED, stored["A@2024"].id, stored["A@2018"].id),
    ]
    assert events[0].details["restored"] is True
    assert outcome.changes.events == {"added": 1, "modified": 2}


async def test_a_takedown_is_never_undone_by_a_later_sighting(
    harness: "PipelineHarness",
) -> None:
    await harness.publish_items(harness.document("A"))
    work = await harness.work("A")
    async with harness.env.session_factory.begin() as session:
        assert await takedown(session, work_id=work.id, note="request 2026-12-16") is True
    events = await harness.events()

    for retrieved_at in (AFTER, AFTER + timedelta(days=365)):
        outcome = await harness.publish_items(
            harness.document("A", articles=(ART1_NEW,), retrieved_at=retrieved_at)
        )
        assert outcome.changes.skipped_withdrawn == 1
        assert outcome.changes.events == {}

    assert await harness.events() == events
    [tombstone] = await tombstones(harness)
    assert (tombstone.work_id, tombstone.reason) == (work.id, TombstoneReason.TAKEDOWN)
    assert await visible(harness, "A") == []
    [a1] = (await expressions(harness)).values()
    assert a1.title == "Wet A" and a1.retrieved_at == NOW


async def test_a_version_taken_down_blocks_the_restore_of_its_work(
    harness: "PipelineHarness",
) -> None:
    # The source withdraws a work one of whose versions was taken down: seeing that
    # version again restores nothing, the work included.
    await harness.publish_items(harness.document("A"))
    a1 = (await expressions(harness))["A@1"]
    async with harness.env.session_factory.begin() as session:
        assert await takedown(session, expression_id=a1.id) is True
    await harness.publish_items(harness.withdrawal("A"))
    events = await harness.events()

    outcome = await harness.publish_items(harness.document("A", retrieved_at=AFTER))

    assert outcome.changes.skipped_withdrawn == 1
    assert await harness.events() == events
    assert {(t.reason, t.work_id is None) for t in await tombstones(harness)} == {
        (TombstoneReason.TAKEDOWN, True),
        (TombstoneReason.SOURCE_WITHDRAWN, False),
    }


@pytest.mark.parametrize(
    ("seen", "served"), [("A@2", ["A@1", "A@2"]), ("A@1", ["A@1"])], ids=["withdrawn", "other"]
)
async def test_a_restore_lifts_the_withdrawal_of_the_version_seen_again_only(
    harness: "PipelineHarness", seen: str, served: list[str]
) -> None:
    # A@2 was withdrawn on its own, then the whole work. Seeing A@2 again brings back the
    # work and A@2; seeing A@1 again brings back the work, and A@2 stays withdrawn.
    await harness.publish_items(harness.document("A"))
    await harness.publish_items(harness.document("A", version="A@2", valid_from="2026-06-01"))
    await harness.publish_items(harness.withdrawal("A", expression_native_id="A@2"))
    await harness.publish_items(harness.withdrawal("A"))
    valid_from = "2026-06-01" if seen == "A@2" else "2026-01-01"

    outcome = await harness.publish_items(
        harness.document("A", version=seen, valid_from=valid_from, retrieved_at=AFTER)
    )

    assert outcome.changes.skipped_withdrawn == 0
    assert outcome.changes.events == {"added": 1}
    assert await visible(harness, "A") == served
    left = [(t.work_id, t.expression_id) for t in await tombstones(harness)]
    if seen == "A@2":
        assert left == []
    else:
        assert left == [(None, (await expressions(harness))["A@2"].id)]


async def test_a_version_withdrawn_after_the_copy_was_retrieved_blocks_the_restore(
    harness: "PipelineHarness",
) -> None:
    # The work was withdrawn before the copy was retrieved, its version after: the copy
    # is older than one of the two withdrawals, so neither is lifted.
    await harness.publish_items(harness.document("A"))
    await harness.publish_items(
        harness.withdrawal("A", expression_native_id="A@1"), staged_at=AFTER + timedelta(days=1)
    )
    await harness.publish_items(harness.withdrawal("A"))
    events = await harness.events()

    outcome = await harness.publish_items(harness.document("A", retrieved_at=AFTER))

    assert outcome.changes.skipped_withdrawn == 1
    assert await harness.events() == events
    assert len(await tombstones(harness)) == 2


async def test_once_staging_is_pruned_the_withdrawal_time_is_the_tombstones(
    harness: "PipelineHarness",
) -> None:
    # The retention job deletes a run's staged rows after the retention. Then the withdrawal's
    # time is when it was published (`withdrawn_at`), which is never earlier.
    await harness.publish_items(harness.document("A"))
    withdrawal = await harness.publish_items(harness.withdrawal("A"))
    published_at = AFTER + timedelta(days=2)
    async with harness.env.session_factory.begin() as session:
        await session.execute(delete(StagedItem).where(StagedItem.run_id == withdrawal.run_id))
        await session.execute(update(Tombstone).values(withdrawn_at=published_at))

    older = await harness.publish_items(harness.document("A", retrieved_at=AFTER))
    assert older.changes.skipped_withdrawn == 1
    newer = await harness.publish_items(
        harness.document("A", retrieved_at=published_at + timedelta(seconds=1))
    )
    assert newer.changes.skipped_withdrawn == 0
    assert await visible(harness, "A") == ["A@1"]


async def test_a_restored_work_can_be_withdrawn_again(harness: "PipelineHarness") -> None:
    await harness.publish_items(harness.document("A"))
    await harness.publish_items(harness.withdrawal("A"))
    await harness.publish_items(harness.document("A", retrieved_at=AFTER))
    outcome = await harness.publish_items(
        harness.withdrawal("A"), staged_at=AFTER + timedelta(days=1)
    )
    assert outcome.changes.withdrawn == 1
    assert await visible(harness, "A") == []
    kinds = [e.kind for e in await harness.events()]
    assert kinds == [ChangeKind.ADDED, ChangeKind.WITHDRAWN, ChangeKind.ADDED, ChangeKind.WITHDRAWN]

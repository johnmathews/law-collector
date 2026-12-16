"""A takedown on a work the source withdrew is kept, and survives a later sighting (W24).

Before W24 a source withdrawal was permanent, so `takedown()` could skip a work that
already had a tombstone. Since a later sighting lifts a `source_withdrawn` tombstone, a
takedown filed meanwhile must not be lost: it turns the source's tombstone into a
takedown in place, or writes its own for a version, and no sighting undoes it. Clients
already got `withdrawn` for what is hidden, so these takedowns emit no second one.
"""

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import select

from lawc.db.models import Expression, Tombstone, TombstoneReason
from lawc.db.repository import Repository
from lawc.pipeline.publish import takedown

if TYPE_CHECKING:
    from tests.pipeline.conftest import PipelineHarness

NOW = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)  # the harness's default retrieval time
STAGED = NOW + timedelta(days=7)  # the harness's default staging time
AFTER = STAGED + timedelta(days=1)


async def tombstones(harness: "PipelineHarness") -> list[Tombstone]:
    async with harness.env.session_factory() as session:
        return list((await session.scalars(select(Tombstone).order_by(Tombstone.id))).all())


async def expression_id(harness: "PipelineHarness", native_id: str) -> int:
    async with harness.env.session_factory() as session:
        found = await session.scalar(select(Expression.id).where(Expression.native_id == native_id))
    assert found is not None, native_id
    return found


async def visible(harness: "PipelineHarness", native_id: str) -> list[str]:
    async with harness.env.session_factory() as session:
        repo = Repository(session)
        found = await repo.resolve(native_id)
        if not found:
            return []
        [work] = found
        return [e.native_id or "" for e in await repo.expressions_of(work.id)]


async def test_a_takedown_of_a_source_withdrawn_work_takes_over_its_tombstone(
    harness: "PipelineHarness",
) -> None:
    await harness.publish_items(harness.document("A"))
    withdrawal = await harness.publish_items(harness.withdrawal("A"))
    work = await harness.work("A")
    events = await harness.events()

    async with harness.env.session_factory.begin() as session:
        assert await takedown(session, work_id=work.id, note="request 2026-12-16") is True

    [tombstone] = await tombstones(harness)
    assert (tombstone.work_id, tombstone.reason, tombstone.run_id, tombstone.note) == (
        work.id,
        TombstoneReason.TAKEDOWN,
        None,
        "request 2026-12-16",
    )
    assert withdrawal.run_id is not None
    assert await harness.events() == events  # clients already got `withdrawn`
    async with harness.env.session_factory.begin() as session:
        assert await takedown(session, work_id=work.id) is False

    outcome = await harness.publish_items(harness.document("A", retrieved_at=AFTER))
    assert outcome.changes.skipped_withdrawn == 1
    assert await harness.events() == events
    assert await visible(harness, "A") == []


async def test_a_version_taken_down_on_a_source_withdrawn_work_stays_down(
    harness: "PipelineHarness",
) -> None:
    await harness.publish_items(harness.document("A"))
    await harness.publish_items(harness.document("A", version="A@2", valid_from="2026-06-01"))
    await harness.publish_items(harness.withdrawal("A"))
    events = await harness.events()
    a1 = await expression_id(harness, "A@1")

    async with harness.env.session_factory.begin() as session:
        assert await takedown(session, expression_id=a1, note="request") is True
    async with harness.env.session_factory.begin() as session:
        assert await takedown(session, expression_id=a1) is False

    assert {(t.work_id is None, t.expression_id, t.reason) for t in await tombstones(harness)} == {
        (False, None, TombstoneReason.SOURCE_WITHDRAWN),
        (True, a1, TombstoneReason.TAKEDOWN),
    }
    assert await harness.events() == events  # the work is hidden: no event

    # Seeing the version taken down again restores nothing.
    again = await harness.publish_items(harness.document("A", retrieved_at=AFTER))
    assert again.changes.skipped_withdrawn == 1
    assert await visible(harness, "A") == []
    # Seeing the other version again restores the work, without the version taken down.
    other = await harness.publish_items(
        harness.document("A", version="A@2", valid_from="2026-06-01", retrieved_at=AFTER)
    )
    assert other.changes.skipped_withdrawn == 0
    assert await visible(harness, "A") == ["A@2"]


async def test_a_takedown_of_a_source_withdrawn_version_takes_over_its_tombstone(
    harness: "PipelineHarness",
) -> None:
    await harness.publish_items(harness.document("A"))
    await harness.publish_items(harness.document("A", version="A@2", valid_from="2026-06-01"))
    await harness.publish_items(harness.withdrawal("A", expression_native_id="A@2"))
    events = await harness.events()
    a2 = await expression_id(harness, "A@2")

    async with harness.env.session_factory.begin() as session:
        assert await takedown(session, expression_id=a2, note="request") is True

    [tombstone] = await tombstones(harness)
    assert (tombstone.expression_id, tombstone.reason, tombstone.run_id, tombstone.note) == (
        a2,
        TombstoneReason.TAKEDOWN,
        None,
        "request",
    )
    assert await harness.events() == events

    # The source withdraws the work, then serves A@2 again: the takedown holds.
    await harness.publish_items(harness.withdrawal("A"))
    outcome = await harness.publish_items(
        harness.document("A", version="A@2", valid_from="2026-06-01", retrieved_at=AFTER)
    )
    assert outcome.changes.skipped_withdrawn == 1
    assert await visible(harness, "A") == []


async def test_a_version_of_a_work_taken_down_can_be_taken_down_too(
    harness: "PipelineHarness",
) -> None:
    await harness.publish_items(harness.document("A"))
    work = await harness.work("A")
    a1 = await expression_id(harness, "A@1")
    async with harness.env.session_factory.begin() as session:
        assert await takedown(session, work_id=work.id) is True
    events = await harness.events()

    async with harness.env.session_factory.begin() as session:
        assert await takedown(session, expression_id=a1) is True
    async with harness.env.session_factory.begin() as session:
        assert await takedown(session, expression_id=a1) is False

    assert [(t.work_id, t.expression_id) for t in await tombstones(harness)] == [
        (work.id, None),
        (None, a1),
    ]
    assert await harness.events() == events

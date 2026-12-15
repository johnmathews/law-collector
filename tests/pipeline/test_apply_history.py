"""Versions that arrive out of order are history: they emit no event (W20, from W9's gate).

The feed reports changes to the current text. A version that arrives after a later one is
already stored (a backfill, or CELLAR's mass re-ingestion) changes nothing current: it is
stored, as-of reads serve it for its dates, and it emits nothing. Two versions of one
date that are both new in one run are ordered (retrieval time, then staged order): only
the newest is diffed against the stored current version, and the older is history.
"""

from datetime import date, timedelta
from typing import TYPE_CHECKING

from sqlalchemy import select

from lawc.db.models import ChangeKind, Expression
from lawc.db.repository import Repository

if TYPE_CHECKING:
    from tests.pipeline.conftest import PipelineHarness

ART1 = ("1", "Toepassing", "Deze wet is van toepassing op alle registers.")
ART2 = ("2", None, "De minister stelt regels over de inrichting van het register.")


def art1(text: str) -> tuple[str, str, str]:
    return (ART1[0], ART1[1], text)


async def expressions(harness: "PipelineHarness") -> dict[str, Expression]:
    async with harness.env.session_factory() as session:
        rows = (await session.scalars(select(Expression).order_by(Expression.id))).all()
    return {row.native_id or "": row for row in rows}


async def text_as_of(harness: "PipelineHarness", on: date) -> str | None:
    async with harness.env.session_factory() as session:
        repo = Repository(session)
        work = await harness.work("A")
        found = await repo.expression_as_of(work.id, on, "nl")
        return found.native_id if found is not None else None


async def test_a_version_between_two_stored_ones_is_history_without_events(
    harness: "PipelineHarness",
) -> None:
    await harness.publish_items(
        harness.document("A", version="A@2015", valid_from="2015-01-01", articles=(ART1,))
    )
    await harness.publish_items(
        harness.document("A", version="A@2024", valid_from="2024-01-01", articles=(art1("Nieuw."),))
    )
    published = await harness.events()
    # A backfill finds the 2018 version afterwards: diffed against 2015 it would report
    # changes that 2024 already superseded. It is history.
    outcome = await harness.publish_items(
        harness.document(
            "A", version="A@2018", valid_from="2018-01-01", articles=(art1("Tussen."),)
        )
    )
    assert await harness.events() == published
    assert outcome.events == 0
    changes = outcome.changes
    assert (changes.historical, changes.new_versions, changes.changed) == (1, 0, 0)
    assert changes.changed_works == 0
    stored = await expressions(harness)
    assert set(stored) == {"A@2015", "A@2018", "A@2024"}
    # As-of reads serve each version for its own dates.
    assert await text_as_of(harness, date(2016, 6, 1)) == "A@2015"
    assert await text_as_of(harness, date(2019, 6, 1)) == "A@2018"
    assert await text_as_of(harness, date(2025, 6, 1)) == "A@2024"


async def test_a_later_version_still_diffs_against_the_one_before_it(
    harness: "PipelineHarness",
) -> None:
    await harness.publish_items(
        harness.document("A", version="A@2015", valid_from="2015-01-01", articles=(ART1,))
    )
    await harness.publish_items(
        harness.document(
            "A", version="A@2018", valid_from="2018-01-01", articles=(art1("Tussen."),)
        )
    )
    before = await harness.events()
    outcome = await harness.publish_items(
        harness.document("A", version="A@2024", valid_from="2024-01-01", articles=(art1("Nieuw."),))
    )
    [event] = await harness.events(after=before[-1].id)
    stored = await expressions(harness)
    assert event.kind is ChangeKind.MODIFIED
    assert (event.expression_id, event.previous_expression_id) == (
        stored["A@2024"].id,
        stored["A@2018"].id,
    )
    assert (outcome.changes.historical, outcome.changes.new_versions) == (0, 1)


async def test_two_new_versions_of_one_date_diff_only_the_newest(
    harness: "PipelineHarness",
) -> None:
    await harness.publish_items(
        harness.document("A", version="A@2015", valid_from="2015-01-01", articles=(ART1,))
    )
    before = await harness.events()
    # Two versions starting 2024-01-01, both new in this run (BWB's `_0` and `_1`): the
    # second, retrieved later, is the one in force; the first is history.
    outcome = await harness.publish_items(
        harness.document(
            "A", version="A@2024_0", valid_from="2024-01-01", articles=(art1("Eerst."),)
        ),
        harness.document(
            "A",
            version="A@2024_1",
            valid_from="2024-01-01",
            articles=(art1("Verbeterd."), ART2),
            retrieved_at=harness.now + timedelta(minutes=1),
        ),
    )
    stored = await expressions(harness)
    events = await harness.events(after=before[-1].id)
    assert [(e.kind, e.details["path"]) for e in events] == [
        (ChangeKind.MODIFIED, "art1"),
        (ChangeKind.ADDED, "art2"),
    ]
    assert {(e.expression_id, e.previous_expression_id) for e in events} == {
        (stored["A@2024_1"].id, stored["A@2015"].id)
    }
    changes = outcome.changes
    assert (changes.historical, changes.new_versions, changes.changed) == (1, 1, 1)
    assert changes.events == {"modified": 1, "added": 1}
    assert outcome.events == 2
    assert await text_as_of(harness, date(2024, 6, 1)) == "A@2024_1"


async def test_the_older_of_two_same_date_versions_is_history_whatever_the_staged_order(
    harness: "PipelineHarness",
) -> None:
    await harness.publish_items(
        harness.document("A", version="A@2015", valid_from="2015-01-01", articles=(ART1,))
    )
    before = await harness.events()
    outcome = await harness.publish_items(
        harness.document(
            "A",
            version="A@2024_1",
            valid_from="2024-01-01",
            articles=(art1("Verbeterd."),),
            retrieved_at=harness.now + timedelta(minutes=1),
        ),
        # Staged second, but retrieved first: the older observation.
        harness.document(
            "A", version="A@2024_0", valid_from="2024-01-01", articles=(art1("Eerst."),)
        ),
    )
    stored = await expressions(harness)
    [event] = await harness.events(after=before[-1].id)
    assert event.kind is ChangeKind.MODIFIED
    assert (event.expression_id, event.previous_expression_id) == (
        stored["A@2024_1"].id,
        stored["A@2015"].id,
    )
    assert "A@2024_0" in stored
    assert (outcome.changes.historical, outcome.changes.new_versions) == (1, 1)


async def test_a_new_work_with_two_versions_of_one_date_is_added_once(
    harness: "PipelineHarness",
) -> None:
    outcome = await harness.publish_items(
        harness.document("A", version="A@1_0", valid_from="2024-01-01", articles=(ART1,)),
        harness.document(
            "A",
            version="A@1_1",
            valid_from="2024-01-01",
            articles=(ART1, ART2),
            retrieved_at=harness.now + timedelta(minutes=1),
        ),
    )
    stored = await expressions(harness)
    [event] = await harness.events()
    assert event.kind is ChangeKind.ADDED
    assert event.details["scope"] == "work"
    assert event.expression_id == stored["A@1_1"].id
    assert event.details["provisions"] == 2
    changes = outcome.changes
    assert (changes.new_works, changes.historical, changes.new_versions) == (1, 1, 0)
    assert changes.events == {"added": 1}

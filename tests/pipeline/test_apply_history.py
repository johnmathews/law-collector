"""Versions that arrive out of order are history: they emit no event (W20, from W9's gate).

The feed reports changes to the current text. A version that arrives after a later one is
already stored (a backfill, or CELLAR's mass re-ingestion) changes nothing current: it is
stored, as-of reads serve it for its dates, and it emits nothing. Two versions of one
date that are both new in one run are ordered (retrieval time, then staged order): only
the newest is diffed against the stored current version, and the older is history.
"""

import itertools
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, update

from lawc.collectors.base import NormalizedDocument, RawSnapshot
from lawc.db.models import ChangeKind, Expression, Run
from lawc.db.repository import Repository
from lawc.pipeline import PublishOutcome
from lawc.pipeline.apply import run_date, source_zone
from lawc.pipeline.verdicts import ChangeSummary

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


# --- in force as of the run's date (W20, gate round 1) ------------------------------- #


async def publish_started(
    harness: "PipelineHarness",
    started_at: datetime,
    *items: tuple[RawSnapshot, NormalizedDocument],
) -> PublishOutcome:
    """Stage `items` in a run that started at `started_at`, then publish it."""
    run_id = await harness.run(*items)
    async with harness.env.session_factory.begin() as session:
        await session.execute(update(Run).where(Run.id == run_id).values(started_at=started_at))
    return await harness.publish(run_id)


async def store_2024_and_a_future_version(harness: "PipelineHarness") -> None:
    await harness.publish_items(
        harness.document("A", version="A@2024", valid_from="2024-01-01", articles=(ART1,))
    )
    # A consolidation that comes into force next year: EU and BWB publish these early.
    await harness.publish_items(
        harness.document("A", version="A@2027", valid_from="2027-08-13", articles=(art1("Later."),))
    )


async def test_a_version_in_force_before_a_stored_future_one_is_announced(
    harness: "PipelineHarness",
) -> None:
    await store_2024_and_a_future_version(harness)
    before = await harness.events()
    # Five days before it comes into force, a version of 2026-12-20 arrives. 2027-08-13
    # is not in force yet, so this is a change clients must hear about.
    outcome = await publish_started(
        harness,
        datetime(2026, 12, 15, 9, 0, tzinfo=UTC),
        harness.document(
            "A", version="A@2026", valid_from="2026-12-20", articles=(art1("Binnenkort."),)
        ),
    )
    stored = await expressions(harness)
    [event] = await harness.events(after=before[-1].id)
    assert event.kind is ChangeKind.MODIFIED
    assert (event.expression_id, event.previous_expression_id) == (
        stored["A@2026"].id,
        stored["A@2024"].id,
    )
    assert (outcome.changes.historical, outcome.changes.new_versions) == (0, 1)


async def test_a_version_older_than_one_in_force_on_the_run_date_is_history(
    harness: "PipelineHarness",
) -> None:
    await store_2024_and_a_future_version(harness)
    published = await harness.events()
    # The same version, collected after 2027-08-13 came into force: history.
    outcome = await publish_started(
        harness,
        datetime(2027, 9, 1, 9, 0, tzinfo=UTC),
        harness.document(
            "A", version="A@2026", valid_from="2026-12-20", articles=(art1("Binnenkort."),)
        ),
    )
    assert await harness.events() == published
    assert (outcome.changes.historical, outcome.changes.new_versions) == (1, 0)


def test_the_run_date_is_the_start_in_the_sources_time_zone() -> None:
    late = datetime(2026, 12, 19, 23, 30, tzinfo=UTC)  # 00:30 on the 20th in Amsterdam
    assert run_date(late, ZoneInfo("Europe/Amsterdam")) == date(2026, 12, 20)
    assert run_date(late, ZoneInfo("UTC")) == date(2026, 12, 19)


def test_a_sources_time_zone_is_its_schedule_time_zone() -> None:
    assert source_zone("nl_bwb") == ZoneInfo("Europe/Amsterdam")
    assert source_zone("eu_cellar") == ZoneInfo("Europe/Amsterdam")
    # A source outside lawc.collectors (a test-only one) is read in UTC.
    assert source_zone("toy_source") == ZoneInfo("UTC")


# --- staging order does not change the result (W20, gate round 1) -------------------- #


def summary(changes: ChangeSummary) -> dict[str, object]:
    """The counts of a change summary, without the run's ids."""
    return {
        name: getattr(changes, name)
        for name in (
            "new_works",
            "new_expressions",
            "new_versions",
            "historical",
            "changed",
            "stale",
            "changed_works",
        )
    } | {"events": dict(changes.events)}


async def feed(harness: "PipelineHarness", after: int = 0) -> list[tuple[object, ...]]:
    """The change feed after `after`, with expression ids replaced by native ids."""
    names = {row.id: native for native, row in (await expressions(harness)).items()}
    return [
        (
            event.kind,
            event.details.get("scope"),
            event.details.get("path"),
            names.get(event.expression_id or 0),
            names.get(event.previous_expression_id or 0),
        )
        for event in await harness.events(after=after)
    ]


ORDERS_OF_THREE = list(itertools.permutations(range(3)))


@pytest.mark.parametrize("order", ORDERS_OF_THREE)
async def test_versions_new_in_one_run_give_the_same_events_in_any_staged_order(
    harness: "PipelineHarness", order: tuple[int, ...]
) -> None:
    await harness.publish_items(
        harness.document("A", version="A@2015", valid_from="2015-01-01", articles=(ART1,))
    )
    before = await harness.events()
    documents = [
        harness.document(
            "A", version="A@2018", valid_from="2018-01-01", articles=(art1("Tussen."),)
        ),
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
    ]
    outcome = await harness.publish_items(*(documents[i] for i in order))
    # As if applied by start date, then retrieval: 2018 against 2015, and the 2024
    # version retrieved last against 2018; 2024_0 is history.
    assert await feed(harness, after=before[-1].id) == [
        (ChangeKind.MODIFIED, "provision", "art1", "A@2018", "A@2015"),
        (ChangeKind.MODIFIED, "provision", "art1", "A@2024_1", "A@2018"),
        (ChangeKind.ADDED, "provision", "art2", "A@2024_1", "A@2018"),
    ]
    assert summary(outcome.changes) == {
        "new_works": 0,
        "new_expressions": 0,
        "new_versions": 2,
        "historical": 1,
        "changed": 2,
        "stale": 0,
        "changed_works": 1,
        "events": {"modified": 2, "added": 1},
    }
    assert await text_as_of(harness, date(2019, 6, 1)) == "A@2018"
    assert await text_as_of(harness, date(2025, 6, 1)) == "A@2024_1"


@pytest.mark.parametrize("order", ORDERS_OF_THREE)
async def test_a_new_works_versions_give_the_same_events_in_any_staged_order(
    harness: "PipelineHarness", order: tuple[int, ...]
) -> None:
    documents = [
        harness.document("A", version="A@2016", valid_from="2016-01-01", articles=(ART1,)),
        harness.document(
            "A", version="A@2018", valid_from="2018-01-01", articles=(art1("Tussen."),)
        ),
        harness.document(
            "A", version="A@2024", valid_from="2024-01-01", articles=(art1("Tussen."), ART2)
        ),
    ]
    outcome = await harness.publish_items(*(documents[i] for i in order))
    assert await feed(harness) == [
        (ChangeKind.ADDED, "work", None, "A@2016", None),
        (ChangeKind.MODIFIED, "provision", "art1", "A@2018", "A@2016"),
        (ChangeKind.ADDED, "provision", "art2", "A@2024", "A@2018"),
    ]
    assert summary(outcome.changes) == {
        "new_works": 1,
        "new_expressions": 0,
        "new_versions": 2,
        "historical": 0,
        "changed": 2,
        "stale": 0,
        "changed_works": 0,  # a work the run creates never counts toward the share
        "events": {"added": 2, "modified": 1},
    }


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
async def test_a_new_languages_versions_give_the_same_events_in_any_staged_order(
    harness: "PipelineHarness", order: tuple[int, ...]
) -> None:
    await harness.publish_items(
        harness.document("A", version="A@2015", valid_from="2015-01-01", articles=(ART1,))
    )
    before = await harness.events()
    documents = [
        harness.document(
            "A", version="A@en2018", valid_from="2018-01-01", language="en", articles=(ART1,)
        ),
        harness.document(
            "A", version="A@en2024", valid_from="2024-01-01", language="en", articles=(ART1,)
        ),
    ]
    outcome = await harness.publish_items(*(documents[i] for i in order))
    # The first English version is the language's `added`; the second has the same text.
    assert await feed(harness, after=before[-1].id) == [
        (ChangeKind.ADDED, "expression", None, "A@en2018", None),
    ]
    changes = outcome.changes
    assert (changes.new_expressions, changes.new_versions, changes.changed) == (1, 1, 0)


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
async def test_a_later_version_unchanged_from_the_stored_one_is_diffed_again(
    harness: "PipelineHarness", order: tuple[int, ...]
) -> None:
    await harness.publish_items(
        harness.document("A", version="A@2015", valid_from="2015-01-01", articles=(ART1,))
    )
    before = await harness.events()
    documents = [
        harness.document(
            "A", version="A@2018", valid_from="2018-01-01", articles=(art1("Tussen."),)
        ),
        # The 2015 text again: unchanged against 2015, a change against 2018.
        harness.document("A", version="A@2024", valid_from="2024-01-01", articles=(ART1,)),
    ]
    outcome = await harness.publish_items(*(documents[i] for i in order))
    assert await feed(harness, after=before[-1].id) == [
        (ChangeKind.MODIFIED, "provision", "art1", "A@2018", "A@2015"),
        (ChangeKind.MODIFIED, "provision", "art1", "A@2024", "A@2018"),
    ]
    changes = outcome.changes
    assert (changes.new_versions, changes.changed, changes.changed_works) == (2, 2, 1)


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
async def test_a_version_due_soon_and_one_after_a_stored_future_version_keep_start_order(
    harness: "PipelineHarness", order: tuple[int, ...]
) -> None:
    await store_2024_and_a_future_version(harness)
    before = await harness.events()
    documents = [
        harness.document(
            "A", version="A@2026", valid_from="2026-12-20", articles=(art1("Binnenkort."),)
        ),
        harness.document(
            "A", version="A@2028", valid_from="2028-01-01", articles=(art1("Nog later."),)
        ),
    ]
    await publish_started(
        harness, datetime(2026, 12, 15, 9, 0, tzinfo=UTC), *(documents[i] for i in order)
    )
    # 2028 follows the stored 2027 version either way; the feed lists them by start.
    assert await feed(harness, after=before[-1].id) == [
        (ChangeKind.MODIFIED, "provision", "art1", "A@2026", "A@2024"),
        (ChangeKind.MODIFIED, "provision", "art1", "A@2028", "A@2027"),
    ]


# --- history leaves the work alone (W20, gate round 1) ------------------------------- #


async def test_a_history_version_does_not_change_the_works_fields(
    harness: "PipelineHarness",
) -> None:
    await harness.publish_items(
        harness.document("A", version="A@2024", valid_from="2024-01-01", articles=(ART1,))
    )
    assert (await harness.work("A")).type == "act"
    # A backfilled 2018 version, retrieved later, says the work was a decree then.
    outcome = await harness.publish_items(
        harness.document(
            "A",
            version="A@2018",
            valid_from="2018-01-01",
            articles=(ART1,),
            type="decree",
            retrieved_at=harness.later,
        )
    )
    assert outcome.changes.historical == 1
    assert (await harness.work("A")).type == "act"

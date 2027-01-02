"""Amendments that a source knows of and has not put in a law's text yet, when they are published.

The rows of a law in one language follow the list in its newest file. A change of the list is no
change of the law: no event, and nothing that holds a run. What `lawc reparse --expressions` does
with a list through the stored files is in `tests/runs/test_correct_effects.py`.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from prometheus_client import REGISTRY
from sqlalchemy import event, func, select, update

from lawc.collectors.base import NormalizedDocument, RawSnapshot, UnappliedAmendment
from lawc.db.models import (
    EffectList,
    Expression,
    ProvisionVersion,
    Run,
    RunVerdict,
    UnappliedEffect,
    Work,
)
from lawc.pipeline import DefaultVerdictProvider, release_run, takedown
from lawc.pipeline.verdicts import CORRECTS

if TYPE_CHECKING:
    from tests.pipeline.conftest import FixedVerdict, PipelineHarness

type Item = tuple[RawSnapshot, NormalizedDocument]

NOW = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)
ART1 = ("1", None, "Deze wet geldt voor iedereen.")
ART2 = ("2", None, "De minister stelt regels over het register.")


def later(hours: int) -> datetime:
    return NOW + timedelta(hours=hours)


def known(*refs: str, **fields: Any) -> dict[str, Any]:
    """What a file says when its source knows of these amendments."""
    return {
        "unapplied_effects": [
            {"source_id": ref, "affecting": f"Stb. 2027, {ref}", **fields} for ref in refs
        ]
    }


def read_as(item: Item, *refs: str) -> Item:
    """The same file, in which a mended reader finds these amendments."""
    raw, document = item
    found = tuple(UnappliedAmendment(source_id=ref, affecting=f"Stb. 2027, {ref}") for ref in refs)
    return raw, document.model_copy(update={"unapplied_effects": found})


async def rows(
    harness: "PipelineHarness", native_id: str = "A", language: str = "nl"
) -> dict[str, UnappliedEffect]:
    async with harness.env.session_factory() as session:
        found = await session.scalars(
            select(UnappliedEffect)
            .join(Work, Work.id == UnappliedEffect.work_id)
            .where(Work.native_id == native_id, UnappliedEffect.language == language)
            .order_by(UnappliedEffect.id)
        )
        return {row.source_ref: row for row in found}


async def list_of(harness: "PipelineHarness") -> EffectList | None:
    async with harness.env.session_factory() as session:
        row: EffectList | None = await session.scalar(select(EffectList))
        return row


async def correct(harness: "PipelineHarness", *items: Item) -> Any:
    """Publish a run that corrects published documents (`lawc reparse --expressions`)."""
    run_id = await harness.run(*items)
    async with harness.env.session_factory.begin() as session:
        await session.execute(update(Run).where(Run.id == run_id).values(stats={CORRECTS: {}}))
    return await harness.publish(run_id)


def changed(outcome: Any) -> tuple[int, int, int]:
    changes = outcome.changes
    return changes.effects_added, changes.effects_changed, changes.effects_removed


# --- the rows follow the newest file ------------------------------------------------------- #


async def test_three_files_of_one_law_leave_two_three_and_one_rows(
    harness: "PipelineHarness",
) -> None:
    """The text is the same each time, so nobody is told and nothing else changes."""
    first = await harness.publish_items(harness.document("A", **known("e1", "e2")))
    assert [*await rows(harness)] == ["e1", "e2"]
    assert changed(first) == (2, 0, 0)
    told = await harness.events()

    second = await harness.publish_items(
        harness.document("A", retrieved_at=later(1), **known("e1", "e2", "e3"))
    )
    assert [*await rows(harness)] == ["e1", "e2", "e3"]
    assert changed(second) == (1, 0, 0)

    third = await harness.publish_items(
        harness.document("A", retrieved_at=later(2), **known("e3")),
        provider=DefaultVerdictProvider(),
    )
    assert third.verdict is RunVerdict.PUBLISHABLE
    assert [*await rows(harness)] == ["e3"]
    assert changed(third) == (0, 0, 2)

    assert await harness.events() == told
    for outcome in (second, third):
        changes = outcome.changes
        assert (changes.documents, changes.metadata_updates, changes.changed) == (1, 1, 0)
        assert (changes.changed_share, outcome.changes.events) == (0.0, {})
        assert (await harness.the_run(outcome.run_id)).changed_count == 0
    assert await harness.count(ProvisionVersion) == 1


async def test_every_field_is_stored_and_the_first_day_is_the_one_in_force(
    harness: "PipelineHarness",
) -> None:
    dates = [{"on": "2027-10-01"}, {"on": "2027-04-06", "part": "for specified purposes"}]
    full = known(
        "e1",
        affecting_url="https://toy.example.test/2027/5",
        affecting_provisions="s. 59(2)",
        affected_provisions="s. 21(2)(e)",
        effect_type="words inserted",
        requires_applied=True,
        dates=dates,
        date_to_come=True,
    )
    outcome = await harness.publish_items(harness.document("A", **full), harness.document("B"))
    row = (await rows(harness))["e1"]
    assert (row.affecting_ref, row.affecting_url) == (
        "Stb. 2027, e1",
        "https://toy.example.test/2027/5",
    )
    assert (row.affecting_provisions, row.affected_provisions) == ("s. 59(2)", "s. 21(2)(e)")
    assert (row.effect_type, row.requires_applied) == ("words inserted", True)
    assert row.in_force_on == date(2027, 4, 6)
    assert row.dates == [
        {"on": "2027-04-06", "part": "for specified purposes"},
        {"on": "2027-10-01", "part": None},
    ]
    assert row.date_to_come is True
    assert (row.observed_at, row.run_id, row.expression_id) == (NOW, outcome.run_id, None)

    bare = await harness.publish_items(harness.document("A", retrieved_at=later(1), **known("e1")))
    row = (await rows(harness))["e1"]
    assert (row.affecting_url, row.affecting_provisions, row.affected_provisions) == (None,) * 3
    assert (row.effect_type, row.requires_applied, row.in_force_on) == (None,) * 3
    assert (row.dates, row.date_to_come) == ([], False)
    assert changed(bare) == (0, 1, 0)


@pytest.mark.parametrize(
    "fields",
    [
        {"affecting": "Stb. 2027, 9"},
        {"affecting_url": "https://toy.example.test/2027/5"},
        {"affecting_provisions": "art. 9"},
        {"affected_provisions": "art. 1"},
        {"effect_type": "repealed"},
        {"requires_applied": False},
        {"dates": [{"on": "2027-04-06"}]},
        {"dates": [{"on": "2027-04-06", "part": "art. 1"}]},
        {"date_to_come": True},
    ],
    ids=lambda fields: "+".join(fields),
)
async def test_an_amendment_that_says_something_else_is_written_again(
    harness: "PipelineHarness", fields: dict[str, Any]
) -> None:
    """Each field counts. Since when the amendment is known stays, and the other rows too."""
    before = known("e1", "e2")
    if fields.get("dates", [{}])[0].get("part"):
        before = known("e1", "e2", dates=[{"on": "2027-04-06"}])  # the day stays, the part is new
    first = await harness.publish_items(harness.document("A", **before))
    old = await rows(harness)
    after = [before["unapplied_effects"][0] | fields, before["unapplied_effects"][1]]
    second = await harness.publish_items(
        harness.document("A", retrieved_at=later(1), unapplied_effects=after)
    )
    new = await rows(harness)
    assert changed(second) == (0, 1, 0)
    assert (new["e1"].id, new["e1"].observed_at) == (old["e1"].id, NOW)
    assert (new["e1"].run_id, new["e2"].run_id) == (second.run_id, first.run_id)
    name = {"affecting": "affecting_ref"}.get(next(iter(fields)), next(iter(fields)))
    assert getattr(new["e1"], name) != getattr(old["e1"], name)


async def test_the_same_list_in_another_order_changes_nothing(harness: "PipelineHarness") -> None:
    days = [
        {"on": "2027-04-06"},
        {"on": "2027-07-01", "part": "art. 2"},
        {"on": "2027-07-01", "part": "art. 3"},
    ]
    first = await harness.publish_items(
        harness.document("A", **known("e1", "e2", dates=days)),
    )
    again = known("e2", "e1", dates=days[::-1])
    second = await harness.publish_items(harness.document("A", retrieved_at=later(1), **again))
    assert changed(second) == (0, 0, 0)
    assert {row.run_id for row in (await rows(harness)).values()} == {first.run_id}


async def test_silence_changes_nothing_and_an_empty_list_clears(
    harness: "PipelineHarness",
) -> None:
    await harness.publish_items(harness.document("A", **known("e1")))
    silent = await harness.publish_items(harness.document("A", retrieved_at=later(1)))
    assert [*await rows(harness)] == ["e1"]
    assert changed(silent) == (0, 0, 0)
    stored = await list_of(harness)
    assert stored is not None
    assert stored.retrieved_at == NOW  # still the list of the first file

    empty = await harness.publish_items(harness.document("A", retrieved_at=later(2), **known()))
    assert await rows(harness) == {}
    assert changed(empty) == (0, 0, 1)
    stored = await list_of(harness)
    assert stored is not None
    assert (stored.retrieved_at, stored.run_id) == (later(2), empty.run_id)


async def test_a_source_that_never_says_leaves_no_trace(harness: "PipelineHarness") -> None:
    await harness.publish_items(harness.document("A"))
    assert await list_of(harness) is None


@pytest.mark.parametrize("newest", [("e1", "e2"), ()], ids=["some", "none"])
async def test_an_older_file_does_not_bring_back_what_a_newer_one_dropped(
    harness: "PipelineHarness", newest: tuple[str, ...]
) -> None:
    newer = harness.document("A", retrieved_at=later(2), **known(*newest))
    await harness.publish_items(newer)
    before = await list_of(harness)
    older = harness.document("A", version="A@0", valid_from="2020-01-01", **known("e0"))
    outcome = await harness.publish_items(older)
    assert outcome.changes.historical == 1  # the old version itself is stored
    assert [*await rows(harness)] == [*newest]
    assert changed(outcome) == (0, 0, 0)
    after = await list_of(harness)
    assert before is not None and after is not None
    assert (after.raw_sha256, after.run_id) == (before.raw_sha256, before.run_id)

    # A file of the same moment counts: a law and its parts can come in one answer.
    same = harness.document(
        "A", version="A@0", valid_from="2020-01-01", retrieved_at=later(2), **known("e3")
    )
    await harness.publish_items(same)
    assert [*await rows(harness)] == ["e3"]


@pytest.mark.parametrize("turned", [False, True], ids=["old-first", "new-first"])
async def test_of_two_files_in_one_run_the_newest_counts(
    harness: "PipelineHarness", turned: bool
) -> None:
    items = [
        harness.document("A", version="A@1", **known("e1", "e2")),
        harness.document(
            "A", version="A@2", valid_from="2026-06-01", retrieved_at=later(1), **known("e2", "e3")
        ),
    ]
    await harness.publish_items(*(items[::-1] if turned else items))
    assert sorted(await rows(harness)) == ["e2", "e3"]


async def test_the_file_of_an_old_version_brings_the_list_of_today(
    harness: "PipelineHarness",
) -> None:
    """A source gives the amendments of today in the file of every version of a law."""
    await harness.publish_items(harness.document("A", version="A@2", valid_from="2026-06-01"))
    old = harness.document(
        "A", version="A@1", valid_from="2020-01-01", retrieved_at=later(1), **known("e1")
    )
    outcome = await harness.publish_items(old)
    assert (outcome.changes.historical, changed(outcome)) == (1, (1, 0, 0))
    assert [*await rows(harness)] == ["e1"]


async def test_a_document_whose_text_is_skipped_still_brings_its_list(
    harness: "PipelineHarness",
) -> None:
    """One version was taken down. The law is still there, and so are its amendments."""
    await harness.publish_items(
        harness.document("A", version="A@1", **known("e1")),
        harness.document("A", version="A@2", valid_from="2026-06-01", **known("e1")),
    )
    async with harness.env.session_factory.begin() as session:
        down = await session.scalar(select(Expression.id).where(Expression.native_id == "A@1"))
        await takedown(session, expression_id=down, note="verzoek")
    outcome = await harness.publish_items(
        harness.document("A", version="A@1", retrieved_at=later(1), **known("e2"))
    )
    assert outcome.changes.skipped_withdrawn == 1
    assert [*await rows(harness)] == ["e2"]


async def test_two_languages_are_two_lists(harness: "PipelineHarness") -> None:
    """Each with a newest file of its own: the Dutch one is newer than both English ones."""
    dutch = harness.document("A", retrieved_at=later(5), **known("e1", "e2"))
    english = harness.document("A", version="A@1.en", language="en", **known("e1"))
    await harness.publish_items(dutch, english)
    assert [*await rows(harness)] == ["e1", "e2"]
    assert [*await rows(harness, language="en")] == ["e1"]
    gone = harness.document("A", version="A@1.en", language="en", retrieved_at=later(1), **known())
    await harness.publish_items(gone)
    assert [*await rows(harness)] == ["e1", "e2"]
    assert await rows(harness, language="en") == {}


async def test_two_laws_can_have_an_amendment_with_one_id(harness: "PipelineHarness") -> None:
    await harness.publish_items(
        harness.document("A", **known("e1")), harness.document("B", **known("e1", "e2"))
    )
    await harness.publish_items(harness.document("A", retrieved_at=later(1), **known()))
    assert (await rows(harness), [*await rows(harness, "B")]) == ({}, ["e1", "e2"])


# --- what it does not do ------------------------------------------------------------------- #


async def test_a_held_run_writes_its_list_at_the_release_but_not_over_a_newer_one(
    harness: "PipelineHarness", fixed_verdict: "type[FixedVerdict]"
) -> None:
    async def hold(hours: int, *refs: str) -> int:
        item = harness.document("A", retrieved_at=later(hours), **known(*refs))
        outcome = await harness.publish_items(item, provider=fixed_verdict(RunVerdict.HELD))
        assert changed(outcome) == (len(refs), 0, 0)  # what the release would do
        return outcome.run_id

    await harness.publish_items(harness.document("A"))
    first, second = await hold(1, "e1"), await hold(2, "e1", "e2")
    assert (await rows(harness), await list_of(harness)) == ({}, None)

    await release_run(harness.env.session_factory, second)
    assert [*await rows(harness)] == ["e1", "e2"]
    late = await release_run(harness.env.session_factory, first)
    assert [*await rows(harness)] == ["e1", "e2"]
    assert changed(late) == (0, 0, 0)


async def test_a_quarantined_run_leaves_nothing(
    harness: "PipelineHarness", fixed_verdict: "type[FixedVerdict]"
) -> None:
    await harness.publish_items(
        harness.document("A", **known("e1")), provider=fixed_verdict(RunVerdict.QUARANTINED)
    )
    assert (await harness.count(UnappliedEffect), await harness.count(EffectList)) == (0, 0)


async def test_a_withdrawn_law_keeps_its_rows(harness: "PipelineHarness") -> None:
    """No read shows them (`tests/api`). The law can come back, and then its newest file counts."""
    await harness.publish_items(harness.document("A", **known("e1")))
    async with harness.env.session_factory.begin() as session:
        await takedown(session, work_id=(await harness.work("A")).id, note="verzoek")
    outcome = await harness.publish_items(
        harness.document("A", retrieved_at=later(1), **known("e2"))
    )
    assert outcome.changes.skipped_withdrawn == 1
    assert [*await rows(harness)] == ["e1"]

    await harness.publish_items(harness.document("B", **known("e1")))
    await harness.publish_items(harness.withdrawal("B"))
    assert [*await rows(harness, "B")] == ["e1"]
    back = harness.document("B", retrieved_at=later(24 * 30), **known("e2"))
    await harness.publish_items(back)
    assert [*await rows(harness, "B")] == ["e2"]


async def test_counting_what_was_published(
    harness: "PipelineHarness", fixed_verdict: "type[FixedVerdict]"
) -> None:
    def counted() -> dict[str, float]:
        return {
            change: REGISTRY.get_sample_value(
                "lawc_pipeline_effects_total", {"source": "toy_source", "change": change}
            )
            or 0.0
            for change in ("added", "changed", "removed")
        }

    start = counted()
    await harness.publish_items(harness.document("A", **known("e1", "e2", "e3")))
    after = known("e1", "e4", "e5") | {}
    after["unapplied_effects"][0]["effect_type"] = "repealed"
    item = harness.document("A", retrieved_at=later(1), **after)
    held = await harness.publish_items(item, provider=fixed_verdict(RunVerdict.HELD))
    assert {name: value - start[name] for name, value in counted().items()} == {
        "added": 3,
        "changed": 0,
        "removed": 0,
    }
    outcome = await release_run(harness.env.session_factory, held.run_id)
    assert {name: value - start[name] for name, value in counted().items()} == {
        "added": 5,
        "changed": 1,
        "removed": 2,
    }
    stats = (await harness.the_run(outcome.run_id)).stats["publish"]
    assert [stats[f"effects_{change}"] for change in ("added", "changed", "removed")] == [2, 1, 2]


# --- a correction -------------------------------------------------------------------------- #


async def test_a_correction_mends_the_list_of_its_file(harness: "PipelineHarness") -> None:
    item = harness.document("A", **known("e1", "e2"))
    await harness.publish_items(item)
    # The file came again unchanged: it is the same file, seen later.
    raw, document = item
    seen = document.expression.model_copy(update={"retrieved_at": later(5)})
    await harness.publish_items((raw, document.model_copy(update={"expression": seen})))

    outcome = await correct(harness, read_as(item, "e2", "e3"))
    assert [*await rows(harness)] == ["e2", "e3"]
    assert changed(outcome) == (1, 0, 1)
    stored = await list_of(harness)
    assert stored is not None
    assert (stored.retrieved_at, stored.run_id) == (later(5), outcome.run_id)  # not back in time


async def test_an_older_correction_does_not_undo_a_newer_one(harness: "PipelineHarness") -> None:
    """Of the same file: both waited for a release, and the newer one was released first."""
    item = harness.document("A", **known("e1"))
    await harness.publish_items(item)
    older, newer = [await harness.run(read_as(item, *refs)) for refs in (("e2",), ("e3", "e4"))]
    async with harness.env.session_factory.begin() as session:
        await session.execute(
            update(Run).where(Run.id.in_([older, newer])).values(stats={CORRECTS: {}})
        )
    await harness.publish(newer)
    outcome = await harness.publish(older)
    assert ([*await rows(harness)], changed(outcome)) == (["e3", "e4"], (0, 0, 0))


async def test_a_correction_of_an_older_file_leaves_the_list(harness: "PipelineHarness") -> None:
    old = harness.document("A", version="A@1", **known("e1"))
    new = harness.document(
        "A", version="A@2", valid_from="2026-06-01", retrieved_at=later(1), **known("e2")
    )
    await harness.publish_items(old, new)
    outcome = await correct(harness, read_as(old, "e1", "e9"))
    assert ([*await rows(harness)], changed(outcome)) == (["e2"], (0, 0, 0))
    # Also when it came at the same moment: it is not the file of the list.
    twin = harness.document("A", version="A@0", valid_from="2020-01-01", retrieved_at=later(1))
    await harness.publish_items(twin)
    await correct(harness, read_as(twin, "e9"))
    assert [*await rows(harness)] == ["e2"]


@pytest.mark.parametrize("version", ["A@1", "A@2"], ids=["same-version", "next-version"])
async def test_a_correction_of_the_newest_file_replaces_the_list_of_an_older_one(
    harness: "PipelineHarness", version: str
) -> None:
    """Our reader missed the list in the newest file, so the one of the file before it stayed."""
    start = {"A@1": "2026-01-01", "A@2": "2026-06-01"}[version]
    newest = harness.document("A", version=version, valid_from=start, retrieved_at=later(24))
    await harness.publish_items(harness.document("A", version="A@1", **known("e1")))
    await harness.publish_items(newest)
    assert [*await rows(harness)] == ["e1"]

    outcome = await correct(harness, read_as(newest, "e1", "e2"))
    assert ([*await rows(harness)], changed(outcome)) == (["e1", "e2"], (1, 0, 0))
    stored = await list_of(harness)
    assert stored is not None
    assert (stored.raw_sha256, stored.retrieved_at) == (newest[0].sha256, later(24))


async def test_a_correction_of_a_file_between_the_list_and_the_newest_changes_nothing(
    harness: "PipelineHarness",
) -> None:
    """The newest file is published too. Nobody knows yet that it has a list."""
    await harness.publish_items(harness.document("A", version="A@1", **known("e1")))
    between = harness.document("A", version="A@2", valid_from="2026-06-01", retrieved_at=later(1))
    newest = harness.document("A", version="A@3", valid_from="2026-07-01", retrieved_at=later(2))
    await harness.publish_items(between, newest)

    await correct(harness, read_as(between, "e2"))
    assert [*await rows(harness)] == ["e1"]
    await correct(harness, read_as(newest, "e3"), read_as(between, "e2"))
    assert [*await rows(harness)] == ["e3"]


async def test_a_law_without_a_list_gets_it_only_from_its_newest_file(
    harness: "PipelineHarness",
) -> None:
    """Its reader did not know of amendments when the files were published. The list and the newer
    file of another law, or of the other language, have no say."""
    old = harness.document("A", version="A@1")
    new = harness.document("A", version="A@2", valid_from="2026-06-01", retrieved_at=later(1))
    await harness.publish_items(
        *(old, new),
        harness.document(
            "A", version="A@1.en", language="en", retrieved_at=later(9), **known("x1")
        ),
        harness.document("B", retrieved_at=later(9), **known("b1")),
    )

    nothing = await correct(harness, read_as(old, "e1"))
    assert await rows(harness) == {}
    assert changed(nothing) == (0, 0, 0)
    both = await correct(harness, read_as(old, "e1"), read_as(new, "e2"))
    assert ([*await rows(harness)], changed(both)) == (["e2"], (1, 0, 0))


async def test_a_withdrawn_version_does_not_keep_a_law_without_a_list(
    harness: "PipelineHarness",
) -> None:
    old = harness.document("A", version="A@1")
    new = harness.document("A", version="A@2", valid_from="2026-06-01", retrieved_at=later(1))
    await harness.publish_items(old, new)
    await harness.publish_items(harness.withdrawal("A", expression_native_id="A@2"))
    await correct(harness, read_as(old, "e1"))
    assert [*await rows(harness)] == ["e1"]


# --- a law with very many ------------------------------------------------------------------ #


@contextmanager
def statements(harness: "PipelineHarness") -> Iterator[list[str]]:
    """Each statement on the two tables. One that the driver sends per row counts per row."""
    seen: list[str] = []
    engine = harness.env.session_factory.kw["bind"].sync_engine

    def note(_c: Any, _cur: Any, sql: str, parameters: Any, _ctx: Any, many: bool) -> None:
        if "unapplied_effect" in sql or "effect_list" in sql:
            seen.extend([sql] * (len(parameters) if many else 1))

    event.listen(engine, "before_cursor_execute", note)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", note)


async def test_a_law_with_1493_amendments_takes_a_few_statements(
    harness: "PipelineHarness",
) -> None:
    refs = [f"key-{number:032x}" for number in range(1493)]
    with statements(harness) as seen:
        await harness.publish_items(harness.document("A", **known(*refs)))
    assert len(seen) == 4, seen  # of which file, what is stored, and two parts
    assert len(await rows(harness)) == 1493

    with statements(harness) as seen:
        same = harness.document("A", retrieved_at=later(1), **known(*refs))
        await harness.publish_items(same)
    assert len(seen) == 2  # of which file, and what is stored

    with statements(harness) as seen:
        other = known(*refs[:200], *(f"new-{number}" for number in range(1200)))
        for amendment in other["unapplied_effects"][:200]:
            amendment["effect_type"] = "repealed"
        outcome = await harness.publish_items(harness.document("A", retrieved_at=later(2), **other))
    assert changed(outcome) == (1200, 200, 1293)
    assert len(seen) == 6  # of which file, what is stored, two parts, and two of the rows that go
    async with harness.env.session_factory() as session:
        types = await session.execute(
            select(UnappliedEffect.effect_type, func.count()).group_by(UnappliedEffect.effect_type)
        )
        assert {name: number for name, number in types} == {"repealed": 200, None: 1200}


async def test_the_version_stays_as_it_is(harness: "PipelineHarness") -> None:
    """A list alone updates no version: nobody finds a law changed that did not change."""
    await harness.publish_items(harness.document("A", articles=[ART1, ART2], **known("e1")))

    async def version() -> tuple[Any, ...]:
        async with harness.env.session_factory() as session:
            row = (await session.scalars(select(Expression))).one()
            return row.id, row.title, row.observed_at, row.source_metadata

    before = await version()
    await harness.publish_items(
        harness.document("A", articles=[ART1, ART2], retrieved_at=later(1), **known("e2"))
    )
    assert await version() == before

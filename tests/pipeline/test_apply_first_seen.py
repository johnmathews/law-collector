"""A source that publishes only its current text (`first_seen`): we date its versions ourselves.

A version starts on the day on which it was first read and ends when the next one starts. Its id
follows from its content, so a text that comes back has the id of an earlier version: it is a new
version all the same, and its id gets a number (`AGAIN` in `lawc.collectors.base`).
"""

import itertools
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select, update

from lawc.collectors.base import NormalizedDocument, RawSnapshot
from lawc.db.models import ChangeKind, Expression, Run, RunVerdict, Tombstone
from lawc.db.models.text_check import CheckState, TextCheck
from lawc.db.repository import Repository
from lawc.db.text_check import Finding, record_findings
from lawc.pipeline import PublishOutcome, release_run, takedown
from lawc.pipeline.first_seen import next_id, source_id
from lawc.pipeline.verdicts import CORRECTS

if TYPE_CHECKING:
    from tests.pipeline.conftest import FixedVerdict, PipelineHarness

type Item = tuple[RawSnapshot, NormalizedDocument]

MORNING = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
TEXTS = {
    "A": "Deze wet is van toepassing op alle registers.",
    "B": "Alleen de minister houdt een register bij.",
    "C": "Een besluit wordt bekendgemaakt binnen twee weken.",
    "D": "De minister houdt het register bij.",
}


def at(day: int, hour: int = 8) -> datetime:
    return MORNING + timedelta(days=day - 1, hours=hour - 8)


def page(
    harness: "PipelineHarness",
    text: str,
    day: int,
    hour: int = 8,
    *,
    version: str | None = None,
    **body: Any,
) -> Item:
    """The page as it was read on a day of December: its version has the name of its text."""
    return harness.document(
        "P",
        version=version or text,
        articles=(("1", None, TEXTS[text]),),
        retrieved_at=at(day, hour),
        first_seen=True,
        **body,
    )


async def publish(harness: "PipelineHarness", *items: Item) -> PublishOutcome:
    return await harness.publish_items(*items, staged_at=at(28))


async def stored(harness: "PipelineHarness") -> list[tuple[str | None, int, int | None]]:
    """(version, first day, day on which it ends) in the order of their first reading."""
    async with harness.env.session_factory() as session:
        rows = await session.scalars(
            select(Expression).order_by(Expression.observed_at, Expression.id)
        )
        return [
            (row.native_id, row.valid_from.day, row.valid_to.day if row.valid_to else None)
            for row in rows
        ]


async def runs_of(harness: "PipelineHarness") -> list[Run]:
    async with harness.env.session_factory() as session:
        return list(await session.scalars(select(Run).order_by(Run.id)))


async def shown(harness: "PipelineHarness", day: int) -> tuple[str | None, str] | None:
    """The version and the text that the API gives for a day."""
    work = await harness.work("P")
    async with harness.env.session_factory() as session:
        repository = Repository(session)
        found = await repository.expression_as_of(work.id, date(2026, 12, day), "nl")
        if found is None:
            return None
        (provision,) = await repository.provisions_of(found.id)
        return found.native_id, provision.text


async def feed(harness: "PipelineHarness", after: int = 0) -> list[tuple[Any, ...]]:
    """(kind, version, version before) of each event."""
    async with harness.env.session_factory() as session:
        rows = await session.execute(select(Expression.id, Expression.native_id))
        names = {row.id: row.native_id for row in rows}
    return [
        (
            event.kind,
            names.get(event.expression_id or 0),
            names.get(event.previous_expression_id or 0),
        )
        for event in await harness.events(after)
    ]


def changes_to(new: str, old: str) -> list[tuple[ChangeKind, str, str]]:
    return [(ChangeKind.MODIFIED, new, old)]


async def test_a_version_keeps_the_day_on_which_it_was_first_read(
    harness: "PipelineHarness",
) -> None:
    await publish(harness, page(harness, "A", 1))
    outcome = await publish(harness, page(harness, "A", 3))
    assert (outcome.changes.unchanged, outcome.changes.metadata_updates) == (1, 0)
    assert await stored(harness) == [("A", 1, None)]

    # Another file with the same content: what it says beside the text is written.
    outcome = await publish(harness, page(harness, "A", 4, page_url="https://a.test/p"))
    assert outcome.changes.metadata_updates == 1
    assert await stored(harness) == [("A", 1, None)]
    assert len(await harness.events()) == 1


async def test_a_new_version_ends_the_one_before_it(harness: "PipelineHarness") -> None:
    await publish(harness, page(harness, "A", 1))
    runs = [run.id for run in await runs_of(harness)]
    outcome = await publish(harness, page(harness, "B", 4))
    assert await stored(harness) == [("A", 1, 4), ("B", 4, None)]
    assert (await shown(harness, 3), await shown(harness, 4)) == (
        ("A", TEXTS["A"]),
        ("B", TEXTS["B"]),
    )
    assert (await feed(harness))[1:] == changes_to("B", "A")
    # The second run did not read A. What the first one said of its text still counts.
    async with harness.env.session_factory() as session:
        read_by = await session.scalars(select(Expression.run_id).order_by(Expression.id))
        assert list(read_by) == [*runs, outcome.run_id]


async def test_another_language_and_another_document_stand_apart(
    harness: "PipelineHarness",
) -> None:
    """Also when the source gives their texts the same id."""
    other = harness.document("Q", version="A", retrieved_at=at(1), first_seen=True)
    await publish(harness, page(harness, "A", 1), other)
    outcome = await publish(harness, page(harness, "A", 4, language="en"))
    assert outcome.changes.new_expressions == 1
    assert await stored(harness) == [("A", 1, None), ("A", 1, None), ("A", 4, None)]
    # And a late copy does not end with a version of another language.
    await publish(harness, page(harness, "B", 2, language="en"))
    await publish(harness, page(harness, "B", 3))
    assert await stored(harness) == [
        ("A", 1, 3),
        ("A", 1, None),
        ("B", 2, 4),
        ("B", 3, None),
        ("A", 4, None),
    ]


async def test_of_two_versions_of_one_day_the_last_is_shown(harness: "PipelineHarness") -> None:
    await publish(harness, page(harness, "A", 1))
    await publish(harness, page(harness, "B", 1, 12))
    # No version can end on its first day, so both are open. The API takes the last one.
    assert await stored(harness) == [("A", 1, None), ("B", 1, None)]
    assert await shown(harness, 1) == ("B", TEXTS["B"])
    assert (await feed(harness))[1:] == changes_to("B", "A")

    await publish(harness, page(harness, "C", 3))
    assert await stored(harness) == [("A", 1, 3), ("B", 1, 3), ("C", 3, None)]
    assert await shown(harness, 1) == await shown(harness, 2) == ("B", TEXTS["B"])
    assert await shown(harness, 3) == ("C", TEXTS["C"])


async def test_a_text_that_comes_back_on_the_same_day(harness: "PipelineHarness") -> None:
    await publish(harness, page(harness, "A", 1))
    await publish(harness, page(harness, "B", 1, 12))
    outcome = await publish(harness, page(harness, "A", 1, 15))
    assert await stored(harness) == [("A", 1, None), ("B", 1, None), ("A~2", 1, None)]
    assert await shown(harness, 1) == ("A~2", TEXTS["A"])
    assert (await feed(harness))[1:] == changes_to("B", "A") + changes_to("A~2", "B")
    assert (outcome.changes.new_versions, outcome.changes.changed_works) == (1, 1)

    assert (await publish(harness, page(harness, "A", 1, 18))).changes.unchanged == 1
    assert len(await stored(harness)) == 3


async def test_a_text_that_comes_back_again_and_again(harness: "PipelineHarness") -> None:
    for day, text in enumerate("ABABABA", start=1):
        await publish(harness, page(harness, text, day))
        assert (await shown(harness, day) or ("", ""))[1] == TEXTS[text]
    assert await stored(harness) == [
        ("A", 1, 2),
        ("B", 2, 3),
        ("A~2", 3, 4),
        ("B~2", 4, 5),
        ("A~3", 5, 6),
        ("B~3", 6, 7),
        ("A~4", 7, None),
    ]
    order = ["A", "B", "A~2", "B~2", "A~3", "B~3", "A~4"]
    assert (await feed(harness))[1:] == [
        event for old, new in itertools.pairwise(order) for event in changes_to(new, old)
    ]


async def test_a_text_that_comes_back_within_one_run(harness: "PipelineHarness") -> None:
    readings = [page(harness, text, 1, 8 + hour) for hour, text in enumerate("ABA")]
    outcome = await publish(harness, *readings)
    assert await shown(harness, 1) == ("A~2", TEXTS["A"])
    assert await feed(harness) == [(ChangeKind.ADDED, "A~2", None)]
    assert (outcome.changes.new_works, outcome.changes.historical) == (1, 2)


async def test_an_id_of_the_source_that_ends_in_a_number_is_no_text_that_came_back(
    harness: "PipelineHarness",
) -> None:
    names = ("2026-03-02", "2026-03-02.2", "2026-03-02", "2026-03-02.2")
    for day, (name, text) in enumerate(zip(names, "ABAB", strict=True), start=1):
        await publish(harness, page(harness, text, day, version=name))
    assert await stored(harness) == [
        ("2026-03-02", 1, 2),
        ("2026-03-02.2", 2, 3),
        ("2026-03-02~2", 3, 4),
        ("2026-03-02.2~2", 4, None),
    ]


# --- a copy that is published late ------------------------------------------------------------ #


async def test_a_late_copy_of_a_text_in_between_gets_its_end(harness: "PipelineHarness") -> None:
    await publish(harness, page(harness, "A", 1))
    await publish(harness, page(harness, "C", 7))
    events = await harness.events()
    outcome = await publish(harness, page(harness, "B", 4))
    assert await stored(harness) == [("A", 1, 4), ("B", 4, 7), ("C", 7, None)]
    assert outcome.changes.historical == 1
    assert await harness.events() == events
    assert await shown(harness, 5) == ("B", TEXTS["B"])
    # The order is that of the readings, and not that of the publishing.
    assert (await publish(harness, page(harness, "C", 8))).changes.unchanged == 1


async def test_a_late_copy_of_the_first_text_gets_its_end(harness: "PipelineHarness") -> None:
    for day, text in ((4, "B"), (7, "C"), (1, "A")):
        await publish(harness, page(harness, text, day))
    assert await stored(harness) == [("A", 1, 4), ("B", 4, 7), ("C", 7, None)]


async def test_a_version_released_after_the_next_one_is_history(
    harness: "PipelineHarness", fixed_verdict: "type[FixedVerdict]"
) -> None:
    """On the day of its run no later version was in force. But one is public by now."""
    await publish(harness, page(harness, "A", 1))
    marked = page(harness, "B", 2, state="no_longer_current")
    held = await harness.run(marked, staged_at=at(2))
    async with harness.env.session_factory.begin() as session:
        began = update(Run).where(Run.id == held).values(started_at=at(2), finished_at=at(2, 9))
        await session.execute(began)
    await harness.publish(held, fixed_verdict(RunVerdict.HELD))
    await publish(harness, page(harness, "C", 3))
    events = await harness.events()
    assert (await feed(harness))[1:] == changes_to("C", "A")

    outcome = await release_run(harness.env.session_factory, held)

    assert (outcome.changes.historical, outcome.changes.changed_works) == (1, 0)
    assert await harness.events() == events
    assert await stored(harness) == [("A", 1, 2), ("B", 2, 3), ("C", 3, None)]


@pytest.mark.parametrize("hidden_by", ["us", "the source"])
async def test_a_version_released_after_a_hidden_one_is_history(
    harness: "PipelineHarness", fixed_verdict: "type[FixedVerdict]", hidden_by: str
) -> None:
    """Nobody can see C, but the source did show it after B: B is over."""
    await publish(harness, page(harness, "A", 1))
    held = await harness.run(page(harness, "B", 2), staged_at=at(2))
    await harness.publish(held, fixed_verdict(RunVerdict.HELD))
    await publish(harness, page(harness, "C", 3))
    if hidden_by == "us":
        await take_down(harness, "C")
    else:
        withdrawal = harness.withdrawal("P", expression_native_id="C", language="nl")
        await harness.publish_items(withdrawal, staged_at=at(4))
    events = await harness.events()

    outcome = await release_run(harness.env.session_factory, held)

    assert (outcome.changes.historical, outcome.changes.changed_works) == (1, 0)
    assert await harness.events() == events
    assert await stored(harness) == [("A", 1, 2), ("B", 2, 3), ("C", 3, None)]


@pytest.mark.parametrize(
    ("read", "named"), [(("B",), {"B"}), (("A", "B"), {"A~2", "B"})], ids=["one", "both"]
)
async def test_an_outdated_copy_does_not_get_the_id_of_another_text(
    harness: "PipelineHarness",
    fixed_verdict: "type[FixedVerdict]",
    read: tuple[str, ...],
    named: set[str],
) -> None:
    """A held run read B while the source had it for a moment. By its release A is known to have
    been there before and after. The row about the text of B stays the row of B."""
    for day, text in ((1, "A"), (2, "B"), (3, "A")):
        await publish(harness, page(harness, text, day))
    pages = [page(harness, text, {"A": 4, "B": 5}[text]) for text in read]
    held = await harness.run(*pages, staged_at=at(5))
    found = [
        Finding(t, raw.sha256, CheckState.DIFFERS, "x")
        for t, (raw, _) in zip(read, pages, strict=True)
    ]
    async with harness.env.session_factory.begin() as session:
        await record_findings(session, await harness.source_id(), held, found)
    await harness.publish(held, fixed_verdict(RunVerdict.HELD))
    await publish(harness, page(harness, "A", 7))

    outcome = await release_run(harness.env.session_factory, held)

    assert outcome.changes.stale == len(read)
    async with harness.env.session_factory() as session:
        assert set(await session.scalars(select(TextCheck.native_id))) == named


async def test_a_correction_that_waited_keeps_the_end_of_its_version(
    harness: "PipelineHarness", fixed_verdict: "type[FixedVerdict]"
) -> None:
    """B is held, a correction of A waits, C is public, and then both are released. The correction
    read A when it was open, and the run that ended A last is older than the correction."""
    await publish(harness, page(harness, "A", 1))
    held = await harness.run(page(harness, "B", 3), staged_at=at(3))
    await harness.publish(held, fixed_verdict(RunVerdict.HELD))
    right = harness.document(
        "P",
        version="A",
        valid_from="2026-12-01",
        articles=(("1", None, "Deze wet geldt overal."),),
        retrieved_at=at(1),
    )
    correction = await harness.run(right, staged_at=at(4))
    async with harness.env.session_factory.begin() as session:
        corrects = update(Run).where(Run.id == correction).values(stats={CORRECTS: {}})
        await session.execute(corrects)
    await harness.publish(correction, fixed_verdict(RunVerdict.HELD))
    await publish(harness, page(harness, "C", 5))

    for waiting in (held, correction):
        await release_run(harness.env.session_factory, waiting)
    assert await stored(harness) == [("A", 1, 3), ("B", 3, 5), ("C", 5, None)]
    assert await shown(harness, 2) == ("A", "Deze wet geldt overal.")


async def test_a_late_copy_belongs_to_the_version_of_its_day(harness: "PipelineHarness") -> None:
    await publish(harness, page(harness, "A", 1))
    await publish(harness, page(harness, "B", 5))
    await publish(harness, page(harness, "A", 9))
    for day, count in ((3, "unchanged"), (8, "stale")):  # A is known, and it came on day 9
        outcome = await publish(harness, page(harness, "A", day))
        assert getattr(outcome.changes, count) == 1, day
    assert await stored(harness) == [("A", 1, 5), ("B", 5, 9), ("A~2", 9, None)]


async def test_a_late_copy_from_between_two_readings_of_one_version_is_outdated(
    harness: "PipelineHarness",
) -> None:
    """The source had another text for a while, and its old one again before we published that."""
    await publish(harness, page(harness, "A", 1))
    await publish(harness, page(harness, "A", 9))
    outcome = await publish(harness, page(harness, "B", 5))
    assert (outcome.changes.stale, outcome.events) == (1, 0)
    assert await stored(harness) == [("A", 1, None)]
    assert await shown(harness, 9) == ("A", TEXTS["A"])


async def test_a_late_copy_from_before_another_one_of_its_day_is_outdated(
    harness: "PipelineHarness",
) -> None:
    await publish(harness, page(harness, "A", 1))
    await publish(harness, page(harness, "B", 1, 12))
    outcome = await publish(harness, page(harness, "C", 1, 10))
    assert (outcome.changes.stale, outcome.events) == (1, 0)
    assert await shown(harness, 1) == ("B", TEXTS["B"])


# --- withdrawals ------------------------------------------------------------------------------ #


async def take_down(harness: "PipelineHarness", version: str) -> None:
    """On a day before every later reading, so that no test passes by the clock of today."""
    async with harness.env.session_factory.begin() as session:
        found = await session.scalar(select(Expression.id).where(Expression.native_id == version))
        await takedown(session, expression_id=found)
        ours = Tombstone.expression_id == found
        await session.execute(update(Tombstone).where(ours).values(withdrawn_at=at(1, 12)))


async def test_a_text_that_was_taken_down_does_not_come_back(harness: "PipelineHarness") -> None:
    await publish(harness, page(harness, "A", 1))
    await take_down(harness, "A")
    await publish(harness, page(harness, "B", 2))
    events = await harness.events()
    outcome = await publish(harness, page(harness, "A", 3))
    assert outcome.changes.skipped_withdrawn == 1
    assert await harness.events() == events
    # The source does not show B any more. That is true also when nobody may see what it shows.
    assert await stored(harness) == [("A", 1, 2), ("B", 2, 3)]
    assert (await shown(harness, 2), await shown(harness, 3)) == (("B", TEXTS["B"]), None)

    assert (await publish(harness, page(harness, "A", 4))).changes.skipped_withdrawn == 1
    assert await stored(harness) == [("A", 1, 2), ("B", 2, 3)]


async def test_the_text_after_a_hidden_one_is_in_force_again(harness: "PipelineHarness") -> None:
    await publish(harness, page(harness, "A", 1))
    await take_down(harness, "A")
    for day, text in ((2, "B"), (4, "A"), (6, "B")):
        await publish(harness, page(harness, text, day))
    assert await stored(harness) == [("A", 1, 2), ("B", 2, 4), ("B~2", 6, None)]
    assert [await shown(harness, day) for day in (3, 5, 6)] == [
        ("B", TEXTS["B"]),
        None,
        ("B~2", TEXTS["B"]),
    ]
    # A copy from before the end belongs to the version that ended, and so does one of its day.
    for day, hour in ((3, 8), (4, 7)):
        await publish(harness, page(harness, "B", day, hour))
    assert len(await stored(harness)) == 3
    await publish(harness, page(harness, "C", 8))
    assert (await feed(harness))[-1:] == changes_to("C", "B~2")
    # A late one from after the hidden text is a version as well, up to the next one.
    await publish(harness, page(harness, "A", 9))
    await publish(harness, page(harness, "D", 13))
    await publish(harness, page(harness, "C", 11))
    assert (await stored(harness))[3:] == [("C", 8, 9), ("C~2", 11, 13), ("D", 13, None)]


async def test_the_same_text_after_a_hidden_one_of_that_day_is_in_force_again(
    harness: "PipelineHarness",
) -> None:
    await publish(harness, page(harness, "A", 1))
    await take_down(harness, "A")
    for day, hour, text in ((2, 8, "B"), (4, 8, "A"), (4, 16, "B")):
        await publish(harness, page(harness, text, day, hour))
    assert await stored(harness) == [("A", 1, 2), ("B", 2, 4), ("B~2", 4, None)]


async def test_a_late_copy_of_the_morning_belongs_to_the_version_that_ended_that_day(
    harness: "PipelineHarness",
) -> None:
    await publish(harness, page(harness, "A", 1))
    await publish(harness, page(harness, "B", 2, 12))
    assert (await publish(harness, page(harness, "A", 2, 7))).changes.unchanged == 1
    assert await stored(harness) == [("A", 1, 2), ("B", 2, None)]


async def test_a_takedown_of_one_version_leaves_the_later_one(harness: "PipelineHarness") -> None:
    for day, text in enumerate("ABA", start=1):
        await publish(harness, page(harness, text, day))
    await take_down(harness, "A")
    assert (await publish(harness, page(harness, "A", 4))).changes.unchanged == 1
    assert await shown(harness, 4) == ("A~2", TEXTS["A"])


async def test_a_version_that_the_source_withdrew_can_come_back(
    harness: "PipelineHarness",
) -> None:
    await publish(harness, page(harness, "A", 1))
    await publish(harness, page(harness, "B", 3))
    await harness.publish_items(
        harness.withdrawal("P", expression_native_id="A", language="nl"), staged_at=at(4)
    )
    outcome = await publish(harness, page(harness, "A", 5))
    assert outcome.changes.new_versions == 1
    assert await shown(harness, 5) == ("A~2", TEXTS["A"])


async def test_the_only_version_that_was_taken_down_stays_hidden(
    harness: "PipelineHarness",
) -> None:
    await publish(harness, page(harness, "A", 1))
    await take_down(harness, "A")
    events = await harness.events()
    for day in (3, 4):
        assert (await publish(harness, page(harness, "A", day))).changes.skipped_withdrawn == 1
    assert await harness.events() == events
    assert await stored(harness) == [("A", 1, None)]  # the source still shows it


async def test_the_only_version_that_the_source_withdrew_can_come_back(
    harness: "PipelineHarness",
) -> None:
    await publish(harness, page(harness, "A", 1))
    await harness.publish_items(
        harness.withdrawal("P", expression_native_id="A", language="nl"), staged_at=at(4)
    )
    start = (await harness.events())[-1].id
    late = await publish(harness, page(harness, "A", 3))  # read before the source withdrew it
    assert (late.changes.skipped_withdrawn, await shown(harness, 5)) == (1, None)
    assert await stored(harness) == [("A", 1, None)]

    await publish(harness, page(harness, "A", 6))
    assert await shown(harness, 6) == ("A~2", TEXTS["A"])
    assert await feed(harness, start) == [(ChangeKind.ADDED, "A~2", None)]
    assert (await publish(harness, page(harness, "A", 7))).changes.unchanged == 1

    # We take the second one down. The first one, which the source withdrew, is no way around that.
    await publish(harness, page(harness, "B", 8))
    await take_down(harness, "A~2")
    assert (await publish(harness, page(harness, "A", 9))).changes.skipped_withdrawn == 1
    assert await stored(harness) == [("A", 1, 6), ("A~2", 6, 8), ("B", 8, 9)]


@pytest.mark.parametrize("whole_page", [False, True])
async def test_a_text_that_was_taken_down_stays_hidden_after_the_source_withdrew_it_too(
    harness: "PipelineHarness", whole_page: bool
) -> None:
    for day, text in ((1, "A"), (3, "B"), (5, "A")):
        await publish(harness, page(harness, text, day))
    await take_down(harness, "A")
    await harness.publish_items(
        harness.withdrawal("P", expression_native_id="A~2", language="nl"), staged_at=at(6)
    )
    if whole_page:
        await harness.publish_items(harness.withdrawal("P"), staged_at=at(6, 9))
    events = await harness.events()
    assert (await publish(harness, page(harness, "A", 7))).changes.skipped_withdrawn == 1
    assert await harness.events() == events
    assert await shown(harness, 7) is None


async def test_a_withdrawn_page_that_comes_back(harness: "PipelineHarness") -> None:
    """With its old text it is the version that we had; with another one a new version."""
    await publish(harness, page(harness, "A", 1))
    for day, text, version in ((5, "A", "A"), (9, "B", "B"), (13, "A", "A~2")):
        await harness.publish_items(harness.withdrawal("P"), staged_at=at(day - 1))
        start = (await harness.events())[-1].id
        await publish(harness, page(harness, text, day))
        (restored, *_) = await harness.events(start)
        assert restored.details["restored"] is True
        assert restored.details["expression_native_id"] == version
    assert await stored(harness) == [("A", 1, 9), ("B", 9, 13), ("A~2", 13, None)]


async def test_a_reading_that_is_published_twice_is_one_version(harness: "PipelineHarness") -> None:
    """Such as the copies of a day that are read once more, also when later ones are there."""
    for day, text in enumerate("ABA", start=1):
        await publish(harness, page(harness, text, day))
    before, events = await stored(harness), await harness.events()
    for day, text in enumerate("ABA", start=1):
        outcome = await publish(harness, page(harness, text, day))
        assert outcome.changes.new_expressions == 0, day
    assert (await stored(harness), await harness.events()) == (before, events)


def test_the_number_in_an_id() -> None:
    assert source_id("A") == ("A", 1)
    assert source_id("A~12") == ("A", 12)
    assert source_id("A~x") == ("A~x", 1)
    assert source_id("A~") == ("A~", 1)
    # A number is never used twice, also when one in between is not there.
    assert next_id("A", ["A", "A~3", "B~7", None]) == "A~4"
    assert next_id("C", ["A", "B~7"]) == "C"


# --- the version before, read again (`lawc.pipeline.read_again`) ------------------------------ #


@pytest.mark.parametrize("known", [True, False])
async def test_the_version_before_is_read_again_when_a_text_comes_back(
    harness: "PipelineHarness", known: bool
) -> None:
    """Staging reads the version that the new one follows, also when its id is known already."""
    harness.reads_again = True
    await publish(harness, page(harness, "A", 1))
    await publish(harness, page(harness, "B", 2))
    outcome = await publish(harness, page(harness, "A" if known else "C", 3))
    assert harness.sinks[-1].read_again.versions == 1
    assert outcome.changes.new_versions == 1

    await publish(harness, page(harness, "A" if known else "C", 4))
    assert harness.sinks[-1].read_again.versions == 0

"""What a source says of a version and of its provisions beside the text, when it is published:
where it applies, the source's own dates, the mark "no longer current", and the kind of a provision.

Only a version that gets another mark is told, with one `state_changed` event. Every other field
is written without an event.
"""

import itertools
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select, update

from lawc.collectors.base import NormalizedDocument, RawSnapshot
from lawc.db.models import ChangeKind, Expression, ExpressionProvision, Provision, Run, RunVerdict
from lawc.pipeline import DefaultVerdictProvider, takedown
from lawc.pipeline.verdicts import CORRECTS
from lawc.vocabulary import ProvisionKind, ProvisionState, VersionState

if TYPE_CHECKING:
    from tests.pipeline.conftest import EventRow, PipelineHarness

type Item = tuple[RawSnapshot, NormalizedDocument]

ART1 = ("1", "Toepassing", "Deze wet is van toepassing op alle registers.")
ART2 = ("2", None, "De minister stelt regels over de inrichting van het register.")
NOW = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)
MARK: dict[str, Any] = {"state": "no_longer_current", "state_since": "2026-12-11"}
MARKED = VersionState.NO_LONGER_CURRENT


def later(hours: int) -> datetime:
    return NOW + timedelta(hours=hours)


def says(art: tuple[str, str | None, str], **facts: Any) -> Any:
    """An article with what the source says of it beside its text."""
    return (*art, facts)


async def versions(harness: "PipelineHarness") -> dict[str, Expression]:
    async with harness.env.session_factory() as session:
        rows = (await session.scalars(select(Expression).order_by(Expression.id))).all()
    return {row.native_id or "": row for row in rows}


async def links(harness: "PipelineHarness", version: str) -> dict[str, tuple[Any, ...]]:
    """What is stored of each provision of a version beside its text."""
    async with harness.env.session_factory() as session:
        rows = await session.execute(
            select(Provision.path, ExpressionProvision)
            .join(Provision, Provision.id == ExpressionProvision.provision_id)
            .join(Expression, Expression.id == ExpressionProvision.expression_id)
            .where(Expression.native_id == version)
        )
        return {
            path: (link.kind, link.extent, link.source_changed_on, link.state)
            for path, link in rows
        }


async def last(harness: "PipelineHarness") -> int:
    return (await harness.events())[-1].id


def told(events: "list[EventRow]") -> list[tuple[Any, ...]]:
    """(kind, the version or the path, the state before, the state after) of each event."""
    return [
        (
            event.kind,
            event.details.get("path") or event.details["expression_native_id"],
            event.details.get("state_before"),
            event.details.get("state_after"),
        )
        for event in events
    ]


# --- the mark of a version --------------------------------------------------------------- #


async def test_a_mark_is_told_once_and_so_is_its_end(harness: "PipelineHarness") -> None:
    await harness.publish_items(harness.document("A"))
    start = await last(harness)

    outcome = await harness.publish_items(harness.document("A", retrieved_at=later(1), **MARK))
    (event,) = await harness.events(start)
    stored = (await versions(harness))["A@1"]
    assert (stored.state, stored.state_since) == (MARKED, date(2026, 12, 11))
    assert (event.kind, event.work_id) == (ChangeKind.STATE_CHANGED, stored.work_id)
    assert (event.expression_id, event.previous_expression_id) == (stored.id, stored.id)
    assert event.provision_id is event.provision_version_id is None
    assert event.previous_provision_version_id is None
    assert event.details == {
        "scope": "expression",
        "language": "nl",
        "valid_from": "2026-01-01",
        "expression_native_id": "A@1",
        "state": "no_longer_current",
        "state_since": "2026-12-11",
        "state_before": None,
        "state_after": "no_longer_current",
    }
    changes = outcome.changes
    assert (changes.metadata_updates, changes.corrections, changes.changed) == (1, 0, 1)
    assert (changes.changed_works, dict(changes.events)) == (1, {"state_changed": 1})
    assert (await harness.the_run(outcome.run_id)).changed_count == 1

    start = event.id
    same = harness.document("A", retrieved_at=later(2), **MARK)
    again = await harness.publish_items(same)
    assert (again.events, again.changes.unchanged) == (0, 1)
    another_file = harness.document("A", retrieved_at=later(3), modified="x", **MARK)
    assert (await harness.publish_items(another_file)).events == 0

    await harness.publish_items(harness.document("A", retrieved_at=later(4)))
    (event,) = await harness.events(start)
    assert event.details == {
        "scope": "expression",
        "language": "nl",
        "valid_from": "2026-01-01",
        "expression_native_id": "A@1",
        "state_before": "no_longer_current",
        "state_after": None,
    }
    stored = (await versions(harness))["A@1"]
    assert (stored.state, stored.state_since) == (None, None)


async def test_a_new_date_of_the_same_mark_is_not_told(harness: "PipelineHarness") -> None:
    await harness.publish_items(harness.document("A", **MARK))
    other = {**MARK, "state_since": "2026-12-12"}
    outcome = await harness.publish_items(harness.document("A", retrieved_at=later(1), **other))
    assert (outcome.events, outcome.changes.metadata_updates) == (0, 1)
    assert (await versions(harness))["A@1"].state_since == date(2026, 12, 12)


async def test_a_mark_that_only_our_reader_found_is_not_told(harness: "PipelineHarness") -> None:
    """The file is the one that we had: the source changed nothing."""
    raw, document = harness.document("A", version="A@1")
    await harness.publish_items((raw, document))
    start = await last(harness)
    found = {"state": MARKED, "retrieved_at": later(1)}
    expression = document.expression.model_copy(update=found)
    marked = document.model_copy(update={"expression": expression})

    outcome = await harness.publish_items((raw, marked))
    assert (await versions(harness))["A@1"].state is MARKED
    assert await harness.events(start) == []
    assert (outcome.changes.metadata_updates, outcome.changes.changed) == (1, 0)
    assert outcome.changes.changed_works == 0

    # The same file again, under a new id of the version.
    renamed = marked.expression.model_copy(update={"native_id": "A@2", "state": None})
    outcome = await harness.publish_items(
        (raw, marked.model_copy(update={"expression": renamed.model_copy()}))
    )
    assert (outcome.changes.new_versions, outcome.events) == (1, 0)


@pytest.mark.parametrize("version", ["A@1", "A@2"])
async def test_a_mark_and_a_text_that_only_our_reader_found(
    harness: "PipelineHarness", version: str
) -> None:
    """The file is the one that we had. The text is told as a correction or a change, and the mark
    not: the source did not set it meanwhile."""
    raw, document = harness.document("A", version="A@1", articles=(ART1,))
    await harness.publish_items((raw, document))
    start = await last(harness)
    (only,) = document.provisions
    read = document.model_copy(
        update={
            "provisions": (only.model_copy(update={"text": "Deze wet geldt overal."}),),
            "expression": document.expression.model_copy(
                update={"state": MARKED, "native_id": version, "retrieved_at": later(1)}
            ),
        }
    )
    await harness.publish_items((raw, read))
    assert [event.kind for event in await harness.events(start)] == [ChangeKind.MODIFIED]
    assert (await versions(harness))[version].state is MARKED

    # Read once more, it is the same; and the source's next file with the mark tells nothing new.
    start = await last(harness)
    assert (await harness.publish_items((raw, read))).changes.unchanged == 1
    text = ("1", "Toepassing", "Deze wet geldt overal.")
    newer = harness.document("A", version=version, articles=(text,), retrieved_at=later(2), **MARK)
    assert (await harness.publish_items(newer)).changes.metadata_updates == 1
    assert await harness.events(start) == []


async def test_a_mark_in_the_same_file_when_the_version_before_is_read_again(
    harness: "PipelineHarness",
) -> None:
    """Today's reader finds the mark and the text in the file of the version before as well."""
    harness.reads_again = True
    raw, document = harness.document("A", version="A@1", articles=(ART1,))
    await harness.publish_items((raw, document))
    start = await last(harness)
    (only,) = document.provisions
    better = only.model_copy(update={"text": "Deze wet geldt overal."})
    harness.reads = (better,)
    found = {"state": MARKED, "native_id": "A@2", "retrieved_at": later(1)}
    expression = document.expression.model_copy(update=found)
    new = document.model_copy(update={"provisions": (better,), "expression": expression})
    await harness.publish_items((raw, new))
    assert [(event.kind, event.details["correction"]) for event in await harness.events(start)] == [
        (ChangeKind.MODIFIED, True)
    ]


async def test_a_first_version_with_a_mark_sends_only_added(harness: "PipelineHarness") -> None:
    outcome = await harness.publish_items(
        harness.document("A", **MARK), harness.document("A", version="A@fr", language="fr", **MARK)
    )
    events = await harness.events()
    assert [event.kind for event in events] == [ChangeKind.ADDED, ChangeKind.ADDED]
    for event in events:
        assert event.details["state"] == "no_longer_current"
        assert event.details["state_since"] == "2026-12-11"
        assert "state_before" not in event.details
    assert outcome.changes.changed_works == 0


async def test_an_event_of_a_version_without_a_mark_says_nothing_of_it(
    harness: "PipelineHarness",
) -> None:
    await harness.publish_items(harness.document("A", articles=(ART1,)))
    changed = harness.document("A", version="A@2", valid_from="2026-02-01", articles=(ART2,))
    await harness.publish_items(changed)
    for event in await harness.events():
        given = event.details.keys()
        assert not {"state", "state_since", "page_url", "provision_kind"} & given


async def test_a_mark_on_history_is_not_told(harness: "PipelineHarness") -> None:
    await harness.publish_items(harness.document("A", version="A@2024", valid_from="2024-01-01"))
    start = await last(harness)
    outcome = await harness.publish_items(
        harness.document("A", version="A@2018", valid_from="2018-01-01", **MARK)
    )
    assert (outcome.changes.historical, outcome.changes.changed_works) == (1, 0)
    assert await harness.events(start) == []
    assert (await versions(harness))["A@2018"].state is MARKED


async def test_a_correction_never_tells_a_mark(harness: "PipelineHarness") -> None:
    await harness.publish_items(harness.document("A", articles=(ART1,)))
    start = await last(harness)
    marked = harness.document("A", retrieved_at=later(1), articles=(ART2,), **MARK)
    run_id = await harness.run(marked)
    async with harness.env.session_factory.begin() as session:
        await session.execute(update(Run).where(Run.id == run_id).values(stats={CORRECTS: {}}))
    await harness.publish(run_id)
    assert {event.kind for event in await harness.events(start)} == {
        ChangeKind.REMOVED,
        ChangeKind.ADDED,
    }


async def test_a_new_version_with_a_mark_and_another_text(harness: "PipelineHarness") -> None:
    await harness.publish_items(harness.document("A", articles=(ART1,)))
    start = await last(harness)
    new = (ART1[0], ART1[1], "Deze wet geldt voor ieder register.")
    marked = harness.document("A", version="A@2", valid_from="2026-02-01", articles=(new,), **MARK)
    outcome = await harness.publish_items(marked)
    events = await harness.events(start)
    assert told(events) == [
        (ChangeKind.MODIFIED, "art1", None, None),
        (ChangeKind.STATE_CHANGED, "A@2", None, "no_longer_current"),
    ]
    assert [event.details["state"] for event in events] == ["no_longer_current"] * 2
    stored = await versions(harness)
    assert events[1].expression_id == stored["A@2"].id
    assert events[1].previous_expression_id == stored["A@1"].id
    assert (outcome.changes.changed, outcome.changes.changed_works) == (1, 1)


async def test_a_new_version_with_only_another_mark(harness: "PipelineHarness") -> None:
    await harness.publish_items(harness.document("A"))
    start = await last(harness)
    outcome = await harness.publish_items(
        harness.document("A", version="A@2", valid_from="2026-02-01", **MARK)
    )
    assert told(await harness.events(start)) == [
        (ChangeKind.STATE_CHANGED, "A@2", None, "no_longer_current")
    ]
    assert (outcome.changes.new_versions, outcome.changes.changed) == (1, 1)
    assert outcome.changes.changed_works == 1


# --- versions of one run that replace each other ------------------------------------------ #


def version(harness: "PipelineHarness", name: str, day: str, hours: int = 0, **mark: Any) -> Item:
    return harness.document("A", version=name, valid_from=day, retrieved_at=later(hours), **mark)


@pytest.mark.parametrize("order", list(itertools.permutations(range(3))))
@pytest.mark.parametrize(
    ("marks", "expected"),
    [
        pytest.param(
            (MARK, {}, {}),
            [("A@2", None, "no_longer_current"), ("A@3b", "no_longer_current", None)],
            id="the first has it",
        ),
        pytest.param(
            (MARK, {}, MARK), [("A@2", None, "no_longer_current")], id="the one of a day goes"
        ),
        pytest.param((MARK, MARK, MARK), [("A@2", None, "no_longer_current")], id="all have it"),
        pytest.param(({}, {}, MARK), [("A@3b", None, "no_longer_current")], id="the last has it"),
        pytest.param(({}, MARK, {}), [], id="only the replaced one has it"),
    ],
)
async def test_versions_of_one_run_tell_a_mark_in_any_staged_order(
    harness: "PipelineHarness",
    order: tuple[int, ...],
    marks: tuple[dict[str, Any], ...],
    expected: list[tuple[Any, ...]],
) -> None:
    await harness.publish_items(harness.document("A"))
    start = await last(harness)
    items = (
        version(harness, "A@2", "2026-02-01", **marks[0]),
        version(harness, "A@3a", "2026-03-01", **marks[1]),
        version(harness, "A@3b", "2026-03-01", 1, **marks[2]),  # replaces A@3a
    )
    outcome = await harness.publish_items(*(items[i] for i in order))
    assert told(await harness.events(start)) == [
        (ChangeKind.STATE_CHANGED, *event) for event in expected
    ]
    changes = outcome.changes
    assert (changes.changed, changes.changed_works) == (len(expected), int(bool(expected)))
    assert dict(changes.events) == ({"state_changed": len(expected)} if expected else {})


# --- the hold rule ------------------------------------------------------------------------- #


async def test_a_whole_source_that_is_marked_at_once_is_held(harness: "PipelineHarness") -> None:
    """The toy source holds above half of its documents."""
    names = ("A", "B", "C", "D")
    await harness.publish_items(*(harness.document(name) for name in names))
    start = await last(harness)
    marked = [harness.document(name, retrieved_at=later(1), **MARK) for name in names]

    outcome = await harness.publish_items(*marked, provider=DefaultVerdictProvider())
    assert outcome.verdict is RunVerdict.HELD
    assert outcome.reason.startswith("4 of 4 published works changed or withdrawn (100%)")
    assert await harness.events(start) == []

    half = await harness.publish_items(*marked[:2], provider=DefaultVerdictProvider())
    assert (half.verdict, half.events) == (RunVerdict.PUBLISHABLE, 2)


# --- a work that comes back, and one that goes --------------------------------------------- #


async def test_a_work_that_comes_back_tells_its_mark(harness: "PipelineHarness") -> None:
    await harness.publish_items(harness.document("A", **MARK))
    await harness.publish_items(harness.withdrawal("A"), staged_at=later(2))
    start = await last(harness)
    await harness.publish_items(harness.document("A", retrieved_at=later(3), **MARK))
    (event,) = await harness.events(start)
    assert (event.kind, event.details["restored"]) == (ChangeKind.ADDED, True)
    assert event.details["state"] == "no_longer_current"
    assert event.details["state_since"] == "2026-12-11"


async def test_a_version_that_goes_tells_its_mark(harness: "PipelineHarness") -> None:
    await harness.publish_items(harness.document("A", **MARK))
    start = await last(harness)
    async with harness.env.session_factory.begin() as session:
        await takedown(session, expression_id=(await versions(harness))["A@1"].id)
    (event,) = await harness.events(start)
    assert (event.kind, event.details["state"]) == (ChangeKind.WITHDRAWN, "no_longer_current")


async def test_each_event_of_a_version_holds_its_page(harness: "PipelineHarness") -> None:
    """The address when the event was written: the version can get another one, an event cannot.
    The event of a text that goes does not point to it."""
    first = harness.document("A", articles=(ART1, ART2), page_url="https://a.test/1")
    await harness.publish_items(first)
    new: dict[str, Any] = {"version": "A@2", "valid_from": "2026-02-01", "articles": (ART2,)}
    new |= {"page_url": "https://a.test/2", **MARK}
    await harness.publish_items(harness.document("A", **new))
    await harness.publish_items(harness.withdrawal("A"), staged_at=later(2))
    await harness.publish_items(harness.document("A", retrieved_at=later(3), **new))
    async with harness.env.session_factory.begin() as session:
        await takedown(session, expression_id=(await versions(harness))["A@2"].id)
    assert [
        (event.kind, event.details.get("page_url"), event.details["scope"])
        for event in await harness.events()
    ] == [
        (ChangeKind.ADDED, "https://a.test/1", "work"),
        (ChangeKind.REMOVED, "https://a.test/2", "provision"),
        (ChangeKind.STATE_CHANGED, "https://a.test/2", "expression"),
        (ChangeKind.WITHDRAWN, None, "work"),
        (ChangeKind.ADDED, "https://a.test/2", "work"),
        (ChangeKind.WITHDRAWN, None, "expression"),
    ]


# --- the other fields: written, never told --------------------------------------------------- #


async def test_the_other_fields_of_a_version_are_written_without_an_event(
    harness: "PipelineHarness",
) -> None:
    first: dict[str, Any] = {
        "extent": ["XX-N"],
        "source_changed_on": "2026-01-05",
        "page_url": "https://a.test/1",
    }
    await harness.publish_items(harness.document("A", **first))
    start = await last(harness)
    stored = (await versions(harness))["A@1"]
    assert (stored.extent, stored.source_changed_on) == (["XX-N"], date(2026, 1, 5))
    assert stored.page_url == "https://a.test/1"

    same = await harness.publish_items(harness.document("A", retrieved_at=later(1), **first))
    assert same.changes.unchanged == 1  # the database has a list, and the document a tuple

    for hours, (name, value, written) in enumerate(
        (
            ("extent", ["XX-N", "XX-S"], ["XX-N", "XX-S"]),
            ("source_changed_on", "2026-01-06", date(2026, 1, 6)),
            ("page_url", "https://a.test/2", "https://a.test/2"),
        ),
        start=2,
    ):
        first[name] = value
        outcome = await harness.publish_items(
            harness.document("A", retrieved_at=later(hours), **first)
        )
        assert outcome.changes.metadata_updates == 1, name
        assert getattr((await versions(harness))["A@1"], name) == written
    await harness.publish_items(harness.document("A", retrieved_at=later(9)))
    stored = (await versions(harness))["A@1"]
    assert (stored.extent, stored.source_changed_on, stored.page_url) == (None, None, None)
    assert await harness.events(start) == []


async def test_what_the_source_says_of_a_provision_is_written_without_an_event(
    harness: "PipelineHarness",
) -> None:
    rule = {"kind": "rule", "extent": ["XX-N"], "source_changed_on": "2026-01-05"}
    await harness.publish_items(harness.document("A", articles=(says(ART1, **rule), ART2)))
    start = await last(harness)
    as_rule = (ProvisionKind.RULE, ["XX-N"], date(2026, 1, 5), None)
    nothing = (None, None, None, None)
    assert await links(harness, "A@1") == {"art1": as_rule, "art2": nothing}

    same = harness.document("A", articles=(says(ART1, **rule), ART2), retrieved_at=later(1))
    assert (await harness.publish_items(same)).changes.unchanged == 1

    for hours, (name, value, place, written) in enumerate(
        (
            ("kind", "guidance", 0, ProvisionKind.GUIDANCE),
            ("extent", ["XX-N", "XX-S"], 1, ["XX-N", "XX-S"]),
            ("source_changed_on", "2026-01-06", 2, date(2026, 1, 6)),
            ("state", "not_in_force", 3, ProvisionState.NOT_IN_FORCE),
        ),
        start=2,
    ):
        rule[name] = value
        outcome = await harness.publish_items(
            harness.document("A", articles=(says(ART1, **rule), ART2), retrieved_at=later(hours))
        )
        assert outcome.changes.metadata_updates == 1, name
        stored = await links(harness, "A@1")
        assert (stored["art1"][place], stored["art2"]) == (written, nothing)
        assert outcome.changes.changed_works == 0
    again = harness.document("A", articles=(says(ART1, **rule), ART2), retrieved_at=later(6))
    assert (await harness.publish_items(again)).changes.unchanged == 1
    assert await harness.events(start) == []


async def test_a_kind_that_only_our_reader_found_is_written(harness: "PipelineHarness") -> None:
    """The file and the metadata are the same: nothing but the kind is another one."""
    raw, document = harness.document("A", version="A@1")
    await harness.publish_items((raw, document))
    start = await last(harness)
    found = [one.model_copy(update={"kind": ProvisionKind.RULE}) for one in document.provisions]
    read = document.model_copy(update={"provisions": tuple(found)})
    assert (await harness.publish_items((raw, read))).changes.metadata_updates == 1
    assert {kind for kind, *_ in (await links(harness, "A@1")).values()} == {ProvisionKind.RULE}
    assert await harness.events(start) == []


async def test_a_new_version_has_its_own_kinds_for_a_text_that_is_the_same(
    harness: "PipelineHarness",
) -> None:
    await harness.publish_items(harness.document("A", articles=(says(ART1, kind="rule"),)))
    start = await last(harness)
    new = harness.document(
        "A", version="A@2", valid_from="2026-02-01", articles=(says(ART1, kind="guidance"),)
    )
    outcome = await harness.publish_items(new)
    assert (await links(harness, "A@1"))["art1"][0] is ProvisionKind.RULE
    assert (await links(harness, "A@2"))["art1"][0] is ProvisionKind.GUIDANCE
    assert await harness.events(start) == []
    assert outcome.changes.changed_works == 0


async def test_an_event_says_what_kind_its_provision_is(harness: "PipelineHarness") -> None:
    """The kind that it has now, and for one that goes the kind that it had."""
    art3 = ("3", None, "Een besluit wordt bekendgemaakt in de Staatscourant.")
    await harness.publish_items(
        harness.document("A", articles=(says(ART1, kind="rule"), says(ART2, kind="guidance")))
    )
    start = await last(harness)
    new = ("1", "Toepassing", "Deze wet is van toepassing op elk register.")
    await harness.publish_items(
        harness.document(
            "A",
            version="A@2",
            valid_from="2026-02-01",
            articles=(says(new, kind="guidance"), says(art3, kind="rule")),
        )
    )
    assert [
        (event.kind, event.details["path"], event.details["provision_kind"])
        for event in await harness.events(start)
    ] == [
        (ChangeKind.REMOVED, "art2", "guidance"),
        (ChangeKind.MODIFIED, "art1", "guidance"),
        (ChangeKind.ADDED, "art3", "rule"),
    ]


async def test_a_text_that_stays_keeps_what_the_source_said_of_it(
    harness: "PipelineHarness",
) -> None:
    """A file that is a second choice replaces neither the text nor the kinds read with it."""
    await harness.publish_items(harness.document("A", articles=(says(ART1, kind="rule"),)))
    raw, second = harness.document("A", articles=(ART2,), retrieved_at=later(1))
    expression = second.expression.model_copy(update={"source_format": "other"})
    second = second.model_copy(update={"expression": expression, "unstated": ("expression.text",)})
    await harness.publish_items((raw, second))
    assert (await links(harness, "A@1"))["art1"][0] is ProvisionKind.RULE

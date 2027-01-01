"""What a source leaves out of an answer is unknown: the published value stays (W78).

On 30 December 2026 the EU's search described some laws in part: the same modification date,
and fewer titles, no dates or no identifiers. Run 63 stored 8 titles of a law that had 24.
"""

from datetime import date
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select

from lawc.collectors.base import NormalizedDocument, RawSnapshot
from lawc.db.models import Expression, ProvisionVersion, RunVerdict
from lawc.db.models.missing import MissingReason, MissingVersion
from lawc.db.models.staging import StagedItem
from lawc.pipeline import PublishOutcome

if TYPE_CHECKING:
    from tests.pipeline.conftest import PipelineHarness

TITLES = {"DEU": "Verordnung", "ENG": "Regulation", "NLD": "Verordening"}
FULL: dict[str, Any] = {
    "title": "Verordening",
    "valid_from": date(2026, 12, 11),
    "valid_to": date(2030, 1, 1),
    "published_on": date(2026, 12, 11),
    "gazette_ref": "2026/2728",
    "metadata": {"eli": "http://x/oj", "amending_acts": ["32026D1", "32026D2"]},
}
WORK: dict[str, Any] = {"celex": "32026D2728", "titles": TITLES, "languages": sorted(TITLES)}
# What the reader gives when the answer lacks the dates, the identifiers and two titles.
PART: dict[str, Any] = {
    "title": "the title inside the file",
    "valid_from": date(2026, 12, 3),  # the document's date
    "valid_to": None,
    "published_on": None,
    "gazette_ref": None,
    "metadata": {"amending_acts": ["32026D1", "32026D2"]},
}
PART_WORK: dict[str, Any] = {"titles": {"ENG": "Regulation (new)"}, "languages": ["ENG"]}
UNSTATED = (
    "expression.title",
    "expression.valid_from",
    "expression.valid_to",
    "expression.published_on",
    "expression.gazette_ref",
    "expression.metadata.eli",
    "work.metadata.celex",
    "work.metadata.titles",
    "work.metadata.languages",
)
type Item = tuple[RawSnapshot, NormalizedDocument]


def item(
    harness: "PipelineHarness",
    fields: dict[str, Any],
    work: dict[str, Any],
    unstated: tuple[str, ...] = (),
    *,
    later: bool = True,
    text: str = "De tekst.",
    version: str = "A@1",
) -> Item:
    raw, document = harness.document(
        "A",
        version=version,
        articles=(("1", None, text),),
        retrieved_at=harness.later if later else harness.now,
    )
    return raw, document.model_copy(
        update={
            "expression": document.expression.model_copy(update=fields),
            "work": document.work.model_copy(update={"metadata": work}),
            "unstated": unstated,
        }
    )


async def stored(harness: "PipelineHarness") -> tuple[dict[str, Any], dict[str, Any]]:
    async with harness.env.session_factory() as session:
        row = (await session.scalars(select(Expression))).one()
    fields = {name: getattr(row, name) for name in FULL if name != "metadata"}
    metadata = {k: v for k, v in row.source_metadata.items() if k in ("eli", "amending_acts")}
    return fields | {"metadata": metadata}, (await harness.work("A")).source_metadata


async def test_what_an_answer_leaves_out_stays_as_it_is_published(
    harness: "PipelineHarness",
) -> None:
    await harness.publish_items(item(harness, FULL, WORK, later=False))
    before = await harness.events()

    outcome = await harness.publish_items(item(harness, PART, PART_WORK, UNSTATED))

    fields, work = await stored(harness)
    assert fields == FULL
    assert work == WORK | {"titles": TITLES | {"ENG": "Regulation (new)"}}  # the new title wins
    # No change: nothing to tell a subscriber, and nothing for the hold rule.
    assert await harness.events() == before
    changes = outcome.changes
    assert (changes.unchanged, changes.metadata_updates, changes.changed_works) == (1, 0, 0)
    assert changes.as_json()["kept"] == dict.fromkeys(sorted(UNSTATED), 1)
    assert changes.as_json()["kept_works"] == 1


async def test_without_the_reader_s_word_a_missing_value_is_removed(
    harness: "PipelineHarness",
) -> None:
    """At the Dutch sources an end date that goes away is meant."""
    await harness.publish_items(item(harness, FULL, WORK, later=False))
    outcome = await harness.publish_items(item(harness, PART, PART_WORK))
    assert await stored(harness) == (PART, PART_WORK)
    assert (outcome.changes.metadata_updates, outcome.changes.as_json()["kept"]) == (1, {})


async def test_a_value_that_the_answer_does_give_replaces_ours(harness: "PipelineHarness") -> None:
    await harness.publish_items(item(harness, FULL, WORK, later=False))
    new = PART | {"gazette_ref": "2026/2729", "title": "Een nieuwe titel"}
    await harness.publish_items(item(harness, new, PART_WORK, ("expression.valid_to",)))
    fields, work = await stored(harness)
    assert fields == new | {"valid_to": FULL["valid_to"]}
    assert work == PART_WORK


async def test_a_complete_answer_later_corrects_a_first_one_in_part(
    harness: "PipelineHarness",
) -> None:
    await harness.publish_items(item(harness, PART, PART_WORK, UNSTATED, later=False))
    assert await stored(harness) == (PART, PART_WORK)  # nothing of ours to keep
    before = await harness.events()
    outcome = await harness.publish_items(item(harness, FULL, WORK))
    assert await stored(harness) == (FULL, WORK)
    assert await harness.events() == before
    changes = outcome.changes
    assert (changes.metadata_updates, changes.new_versions, changes.changed) == (1, 0, 0)
    assert changes.as_json()["kept"] == {}


async def test_a_new_text_is_published_and_the_rest_stays(harness: "PipelineHarness") -> None:
    await harness.publish_items(item(harness, FULL, WORK, later=False))
    outcome = await harness.publish_items(
        item(harness, PART, PART_WORK, UNSTATED, text="Een andere tekst.")
    )
    assert (await stored(harness))[0] == FULL
    assert (outcome.changes.corrections, outcome.changes.changed) == (1, 1)


async def test_a_new_version_keeps_what_the_law_has(harness: "PipelineHarness") -> None:
    """The version has no row to keep anything from; the law it belongs to has."""
    await harness.publish_items(item(harness, FULL, WORK, later=False))
    fields = PART | {"valid_from": date(2027, 1, 1)}
    await harness.publish_items(item(harness, fields, PART_WORK, UNSTATED, version="A@2"))
    assert (await harness.work("A")).source_metadata["languages"] == sorted(TITLES)
    async with harness.env.session_factory() as session:
        row = await session.scalar(select(Expression).where(Expression.native_id == "A@2"))
    assert row is not None and (row.published_on, row.valid_to) == (None, None)


async def test_a_kept_end_that_no_longer_fits_the_start_is_not_kept(
    harness: "PipelineHarness",
) -> None:
    await harness.publish_items(item(harness, FULL, WORK, later=False))
    fields = FULL | {"valid_from": date(2031, 1, 1), "valid_to": None}
    outcome = await harness.publish_items(item(harness, fields, WORK, ("expression.valid_to",)))
    assert (await stored(harness))[0] == fields
    assert outcome.changes.as_json()["kept"] == {}


async def test_a_new_end_that_does_not_fit_the_kept_start_is_not_stored(
    harness: "PipelineHarness",
) -> None:
    """The start is ours and the end is theirs. The database refuses such a pair, and one
    document would stop the whole run."""
    await harness.publish_items(item(harness, FULL, WORK, later=False))
    fields = PART | {"valid_to": date(2026, 12, 8)}  # after their start, before ours
    unstated = tuple(name for name in UNSTATED if name != "expression.valid_to")
    outcome = await harness.publish_items(item(harness, fields, PART_WORK, unstated))
    assert outcome.verdict is RunVerdict.PUBLISHABLE
    assert (await stored(harness))[0] == FULL | {"valid_to": None}


@pytest.mark.parametrize(
    ("ours", "theirs", "stays"),
    [
        (date(2006, 6, 7), date(2004, 12, 2), date(2004, 12, 2)),
        (date(2004, 12, 2), date(2006, 6, 7), date(2004, 12, 2)),
    ],
)
async def test_the_first_publication_that_the_source_gave_counts(
    harness: "PipelineHarness", ours: date, theirs: date, stays: date
) -> None:
    dates = ("expression.published_on", "expression.valid_from")
    old, new = ({"published_on": day, "valid_from": day} for day in (ours, theirs))
    await harness.publish_items(item(harness, FULL | old, WORK, dates, later=False))
    await harness.publish_items(item(harness, FULL | new, WORK, dates))
    fields = (await stored(harness))[0]
    assert (fields["published_on"], fields["valid_from"]) == (stays, stays)


async def test_without_a_publication_date_a_corrected_document_date_moves_the_start(
    harness: "PipelineHarness",
) -> None:
    first = PART | {"source_declared": False}
    await harness.publish_items(item(harness, first, PART_WORK, UNSTATED, later=False))
    moved = first | {"valid_from": date(2026, 12, 2)}
    outcome = await harness.publish_items(item(harness, moved, PART_WORK, UNSTATED))
    assert (await stored(harness))[0]["valid_from"] == date(2026, 12, 2)
    assert outcome.changes.as_json()["kept"] == {}


SECOND = ("expression.text", "expression.metadata.format")


def file(source_format: str) -> dict[str, Any]:
    metadata = FULL["metadata"] | {"format": source_format}
    return FULL | {"source_format": source_format, "metadata": metadata}


async def test_a_text_from_a_second_choice_of_file_does_not_replace_ours(
    harness: "PipelineHarness",
) -> None:
    first = item(harness, file("formex"), WORK, later=False)
    await harness.publish_items(first)
    before = await harness.events()
    outcome = await harness.publish_items(
        item(harness, file("xhtml"), WORK, SECOND, text="De tekst (uit XHTML).")
    )
    async with harness.env.session_factory() as session:
        row = (await session.scalars(select(Expression))).one()
        [text] = await session.scalars(select(ProvisionVersion.text))
    # The text and all that says where it came from stay together.
    assert (row.source_format, row.source_metadata["format"], text) == (
        "formex",
        "formex",
        "De tekst.",
    )
    assert row.raw_sha256 == first[0].sha256
    assert await harness.events() == before
    assert (outcome.changes.unchanged, outcome.changes.changed) == (1, 0)
    assert outcome.changes.as_json()["kept"] == dict.fromkeys(sorted(SECOND), 1)


async def test_a_kept_text_keeps_its_time_so_a_newer_one_still_replaces_it(
    harness: "PipelineHarness",
) -> None:
    """A held run read the changed Formex before CELLAR lost it. Released after the run that met
    only the XHTML, its text is newer than the published one."""
    await harness.publish_items(item(harness, file("formex"), WORK, later=False))
    raw, document = item(harness, file("formex"), WORK, text="De gewijzigde tekst.")
    between = harness.now + (harness.later - harness.now) / 2
    newer = document.expression.model_copy(update={"retrieved_at": between})
    held = await harness.run((raw, document.model_copy(update={"expression": newer})))
    work = WORK | {"celex": "32026D9999"}
    kept = await harness.publish_items(item(harness, file("xhtml"), work, SECOND, text="XHTML."))
    async with harness.env.session_factory() as session:
        row = (await session.scalars(select(Expression))).one()
    assert row.retrieved_at == harness.now
    assert kept.changes.as_json()["kept_texts"] == ["A@1"]
    # The law's own fields still follow the newest answer.
    assert (await harness.work("A")).source_metadata["celex"] == "32026D9999"

    outcome = await harness.publish(held)
    assert (outcome.changes.stale, outcome.changes.corrections) == (0, 1)


async def test_a_version_whose_text_is_kept_is_not_missing(harness: "PipelineHarness") -> None:
    """The text and its time stay those of the Formex. The document is ours all the same, so a
    notice that names it goes, and that of another version stays (W75)."""
    await harness.publish_items(item(harness, file("formex"), WORK, later=False))
    source_id = await harness.source_id()
    async with harness.env.session_factory.begin() as session:
        for document in ("A@1", "A@2"):
            session.add(
                MissingVersion(
                    source_id=source_id,
                    native_id=document,
                    work_native_id="A",
                    language="nl",
                    valid_from=FULL["valid_from"],
                    reason=MissingReason.NOT_DELIVERED,
                )
            )
    kept = await harness.publish_items(item(harness, file("xhtml"), WORK, SECOND, text="XHTML."))
    async with harness.env.session_factory() as session:
        row = (await session.scalars(select(Expression))).one()
        missing = list(await session.scalars(select(MissingVersion.native_id)))
    assert kept.changes.as_json()["kept_texts"] == ["A@1"]
    assert (row.source_format, row.retrieved_at) == ("formex", harness.now)
    assert missing == ["A@2"]


@pytest.mark.parametrize(("old", "new"), [("xhtml", "xhtml"), ("xhtml", "formex")])
async def test_a_second_choice_of_file_is_itself_replaced(
    harness: "PipelineHarness", old: str, new: str
) -> None:
    await harness.publish_items(item(harness, file(old), WORK, SECOND, later=False))
    unstated = SECOND if new == "xhtml" else ()
    outcome = await harness.publish_items(
        item(harness, file(new), WORK, unstated, text="De nieuwe tekst.")
    )
    assert (outcome.changes.corrections, outcome.changes.as_json()["kept"]) == (1, {})


async def test_what_the_law_itself_loses_is_counted(harness: "PipelineHarness") -> None:
    work = WORK | {"cdm_types": ["act", "regulation"], "class": "act"}
    await harness.publish_items(item(harness, FULL, work, later=False))
    raw, document = item(harness, FULL, {"cdm_types": ["act"], "titles": TITLES, "class": "act"})
    law = document.work.model_copy(update={"type": "other"})
    outcome = await harness.publish_items((raw, document.model_copy(update={"work": law})))
    assert outcome.changes.as_json()["lost"] == {
        "work.metadata.cdm_types": 1,
        "work.metadata.celex": 1,
        "work.metadata.languages": 1,
        "work.type": 1,
    }


async def test_the_amending_acts_of_two_answers_are_joined(harness: "PipelineHarness") -> None:
    """The EU gave 32023D2447 one act, then two, then one again, within three hours. The same
    acts once more are no change."""
    names = ("expression.metadata.amending_acts",)

    def answer(*acts: str, later: bool = True) -> Item:
        fields = FULL | {"metadata": FULL["metadata"] | {"amending_acts": list(acts)}}
        return item(harness, fields, WORK, names, later=later)

    await harness.publish_items(answer("32026D2", later=False))
    for given, updated in ((("32026D1",), 1), (("32026D2",), 0), (("32026D1", "32026D2"), 0)):
        changes = (await harness.publish_items(answer(*given))).changes
        assert (await stored(harness))[0] == FULL
        assert (changes.metadata_updates, changes.as_json()["lost"]) == (updated, {})


async def test_a_shorter_list_is_stored_and_counted(harness: "PipelineHarness") -> None:
    """A list that the reader does not name: fewer values can be right."""
    await harness.publish_items(item(harness, FULL, WORK, later=False))
    fields = FULL | {"metadata": FULL["metadata"] | {"amending_acts": ["32026D1"]}}
    outcome = await harness.publish_items(item(harness, fields, WORK))
    assert (await stored(harness))[0] == fields
    assert outcome.changes.as_json()["lost"] == {"expression.metadata.amending_acts": 1}


async def test_a_row_staged_before_this_rule_says_nothing_was_left_out(
    harness: "PipelineHarness",
) -> None:
    await harness.publish_items(item(harness, FULL, WORK, later=False))
    run = await harness.run(item(harness, PART, PART_WORK, UNSTATED))
    async with harness.env.session_factory.begin() as session:
        [row] = await session.scalars(select(StagedItem).where(StagedItem.run_id == run))
        assert row.document is not None
        row.document = {key: value for key, value in row.document.items() if key != "unstated"}
    outcome: PublishOutcome = await harness.publish(run)
    assert await stored(harness) == (PART, PART_WORK)
    assert outcome.changes.as_json()["kept"] == {}


@pytest.mark.parametrize("name", ["title", "expression.titel", "work.metadata.", "work.type"])
def test_a_field_that_cannot_be_kept_is_refused(harness: "PipelineHarness", name: str) -> None:
    _, document = harness.document("A")
    with pytest.raises(ValueError, match="unstated"):
        NormalizedDocument.model_validate(document.model_dump() | {"unstated": [name]})

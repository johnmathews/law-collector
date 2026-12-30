"""Leave out one thing at a time from every recorded EU answer: nothing published gets poorer.

CELLAR's search describes works in part for a time (docs/sources/eu-cellar.md §3.1). For each
recorded answer this publishes a law from the whole answer, then from the answer without one key
or without one value of a key, then from the whole one again. No event may leave and no run may
fail. A new field of the reader is covered without a word here.
"""

from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import NAMESPACE_URL, uuid5

import pytest
from sqlalchemy import select

from lawc.collectors.base import DocRef, NormalizedDocument, RawSnapshot
from lawc.collectors.eu_cellar.classify import ACT_CONSOLIDATED, classify, work_native_id
from lawc.collectors.eu_cellar.document import parse_document
from lawc.collectors.eu_cellar.sparql import group_metadata, parse_select
from lawc.collectors.registry import load_source_package
from lawc.db.models import Expression, RunVerdict, Work
from lawc.runs.replay import FixtureMeta

if TYPE_CHECKING:
    from tests.pipeline.conftest import PipelineHarness

EU = Path(__file__).resolve().parents[2] / "src/lawc/collectors/eu_cellar"
RECORDED = Path(__file__).resolve().parents[1] / "collectors/eu_cellar/recorded"
SCHEMAS = tuple(load_source_package(EU).config.schema_versions)
START = datetime(2026, 12, 1, tzinfo=UTC)
type Answer = dict[str, list[str]]
type Item = tuple[RawSnapshot, NormalizedDocument]

TAKEN = {
    "type",
    "work.cdm_types",
    "work.class",
    "work.dates_entry_into_force",
    "expression.amending_acts",
    "expression.dates_entry_into_force",
}
"""What a shorter answer may change: a list with fewer values can be right. Each
is counted, but for the class, which is always the type. A later end is taken too (`is_later`)."""

OF_A_RUN = {"id", "work_id", "run_id", "retrieved_at", "updated_at", "observed_at"}

BODIES = {
    (True, "fmx4", "en"): "swapped_names_consolidation_en.raw.zip",
    (False, "fmx4", "en"): "formex04_decision_en.raw.zip",
    (True, "xhtml", "en"): "oj_c_notice_xhtml.raw.xhtml",
    (False, "xhtml", "en"): "oj_c_notice_xhtml.raw.xhtml",
    (False, "fmx4", "nl"): "oj_c_notice_nl.raw.zip",
    (False, "xhtml", "nl"): "xhtml_zip_decision_with_agreement_nl.raw.zip",
}
"""A small file for each kind of text: this test is about what describes it."""


def answers() -> dict[str, tuple[str, Answer]]:
    """The recorded answers that give a document: by name, with the language to read."""
    out: dict[str, tuple[str, Answer]] = {}
    for path in sorted((EU / "fixtures").glob("*.meta.json")):
        ref = FixtureMeta.model_validate_json(path.read_bytes()).ref
        metadata: Any = ref.hints.get("metadata")
        if metadata is not None:
            out[path.name.removesuffix(".meta.json")] = (str(ref.language), metadata)
    for path in sorted(RECORDED.glob("sparql-metadata-*.json")):
        for work, metadata in group_metadata(parse_select(path.read_bytes())).items():
            out[f"{path.stem}/{work[:8]}"] = ("en", metadata)
    # Some that no recorded answer shows.
    language, act = out["gdpr_en"]
    out["an end before the publication"] = language, act | {"date_end_of_validity": ["2016-04-30"]}
    out["two ends"] = language, act | {"date_end_of_validity": ["2026-12-31", "2027-12-31"]}
    out["an end and none"] = language, act | {"date_end_of_validity": ["2017-05-31", "9999-12-31"]}
    language, act = out["formex01_regulation_en"]  # published on 2004-12-02 and 2006-06-07
    out["an end between two issues"] = language, act | {"date_end_of_validity": ["2005-12-31"]}
    language, act = out["oj_c_notice_en"]
    out["both dates"] = language, act | {"issue_date": ["2026-12-09", "2026-12-14"]}
    return {name: found for name, found in out.items() if item("x", *found, day=0) is not None}


def gaps(language: str, whole: Answer) -> Iterator[tuple[str, Answer]]:
    """The answer without each key, and without each value of a key that has more."""
    code = {"en": "ENG", "nl": "NLD"}[language]
    for key, values in whole.items():
        if key == "modified":
            continue
        yield key, {other: found for other, found in whole.items() if other != key}
        some = [v for v in values if v.startswith((code, "BUL"))] if key == "title" else values
        for value in some if len(values) > 1 else ():
            yield f"{key} {value[-40:]}", whole | {key: [v for v in values if v != value]}


def item(name: str, language: str, answer: Answer, *, day: int) -> Item | None:
    """The document that the collector would read for this answer, as a law named `name`."""
    cellar_id = str(uuid5(NAMESPACE_URL, name))
    if len(answer.get("based_on_celex", ())) == 1:  # a series of its own for each name
        answer = answer | {"based_on_celex": [f"3{cellar_id[:8]}"]}
    found = classify(cellar_id, answer)
    if found.cls is None or language not in found.languages:
        return None  # skipped: nothing is read, and nothing published changes
    fmt = found.languages[language]
    native_id = work_native_id(found.cls, cellar_id, answer)
    assert native_id is not None
    ref = DocRef(
        native_id=native_id,
        url=f"https://publications.europa.eu/resource/cellar/{cellar_id}",
        expression_native_id=f"{cellar_id}.{language}",
        language=language,
        hints={
            "cellar_id": cellar_id,
            "class": found.cls,
            "language_code": {"en": "ENG", "nl": "NLD"}[language],
            "format": fmt,
            "formats": list(found.formats[language]),
            "metadata": {key: list(values) for key, values in answer.items()},
        },
    )
    body = EU / "fixtures" / BODIES[found.cls == ACT_CONSOLIDATED, fmt, language]
    raw = RawSnapshot.from_bytes(
        ref, body.read_bytes(), source_url=str(ref.url), retrieved_at=START + timedelta(days=day)
    )
    return raw, parse_document(raw, schema_versions=SCHEMAS)


async def published(harness: "PipelineHarness") -> dict[str, dict[str, Any]]:
    """Every published document, with its law's own fields, by its id."""
    columns = [column.key for column in Expression.__table__.columns if column.key not in OF_A_RUN]
    async with harness.env.session_factory() as session:
        rows = await session.execute(select(Expression, Work).join(Work))
        return {
            str(row.native_id): {name: getattr(row, name) for name in columns}
            | {f"expression.{key}": value for key, value in row.source_metadata.items()}
            | {"source_metadata": None, "type": work.type}
            | {f"work.{key}": value for key, value in work.source_metadata.items()}
            for row, work in rows
        }


COUNTED_AS = {
    "type": "work.type",
    "work.cdm_types": "work.metadata.cdm_types",
    "work.dates_entry_into_force": "work.metadata.dates_entry_into_force",
    "expression.amending_acts": "expression.metadata.amending_acts",
    "expression.dates_entry_into_force": "expression.metadata.dates_entry_into_force",
    "valid_to": "expression.valid_to",
}
"""The name of each field that may change in `stats.publish.lost`."""


def is_later(parts: dict[str, Answer], change: tuple[str, str, str, str]) -> bool:
    """Whether the end moved to a later day, or to the "no end" that the answer writes out."""
    gap, _, old, new = change
    ends = parts[gap]["date_end_of_validity"] if gap.startswith("date_end_of_validity ") else []
    return new > old if new != "None" else ends == ["9999-12-31"]


@pytest.mark.parametrize("name", sorted(answers()))
async def test_nothing_published_gets_poorer(harness: "PipelineHarness", name: str) -> None:
    language, whole = answers()[name]
    parts = dict(gaps(language, whole))
    ids = {str(uuid5(NAMESPACE_URL, what)): what for what in parts}

    async def publish(day: int, by_name: dict[str, Answer]) -> dict[str, Any]:
        items = [item(what, language, answer, day=day) for what, answer in by_name.items()]
        outcome = await harness.publish_items(*(found for found in items if found is not None))
        assert outcome.verdict is RunVerdict.PUBLISHABLE, outcome.reason
        return outcome.changes.as_json()

    await publish(0, dict.fromkeys(parts, whole))
    before, events = await published(harness), await harness.events()
    counts = await publish(1, parts)
    changed = {
        (ids[document.rpartition(".")[0]], field, str(old)[:80], str(after.get(field))[:80])
        for document, after in (await published(harness)).items()
        for field, old in before[document].items()
        if after.get(field) != old
    }
    # A gap that names a value (`key value`) left a list shorter; the others left out the key.
    taken = {change for change in changed if " " in change[0] and change[1] in TAKEN}
    ends = {change for change in changed if change[1] == "valid_to" and is_later(parts, change)}
    assert changed - taken - ends == set()
    assert (await harness.events()) == events
    expected = Counter(COUNTED_AS.get(field) for _, field, *_ in changed)
    del expected[None]
    assert counts["lost"] == dict(expected)
    await publish(2, dict.fromkeys(parts, whole))
    assert await published(harness) == before
    assert (await harness.events()) == events


@pytest.mark.parametrize("name", sorted(answers()))
async def test_a_first_answer_in_part_is_completed_by_the_next(
    harness: "PipelineHarness", name: str
) -> None:
    language, whole = answers()[name]
    parts = dict(gaps(language, whole))
    first = [item(what, language, answer, day=0) for what, answer in parts.items()]
    await harness.publish_items(*(found for found in first if found is not None))
    then = [item(what, language, whole, day=1) for what in parts]
    documents = [found for found in then if found is not None]
    await harness.publish_items(*documents)
    rows = await published(harness)
    assert len(rows) == len(documents) == len(parts)
    for raw, document in documents:
        row = rows[str(document.expression.native_id)]
        fields = document.expression.model_dump(exclude={"metadata", "retrieved_at"})
        expected = (
            fields
            | {"raw_sha256": raw.sha256, "type": document.work.type}
            | {f"expression.{key}": value for key, value in document.expression.metadata.items()}
            | {f"work.{key}": value for key, value in document.work.metadata.items()}
        )
        assert {field: row[field] for field in expected} == expected

"""The class of each document, and what the sources of before W10 do not say.

`class_of` (a row in hand) and `has_class` (SQL) are two forms of one rule: the same works go
through both. The golden files of the three sources show what their readers give."""

import importlib.util
from collections import Counter
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.collectors.base import NormalizedExpression, NormalizedProvision
from lawc.collectors.classes import class_of, has_class
from lawc.collectors.eu_cellar import sparql as eu_cellar_sparql
from lawc.collectors.eu_cellar.classify import classify
from lawc.collectors.eu_cellar.document import _work_metadata
from lawc.collectors.registry import RegisteredSource, Registry, load_source_package
from lawc.collectors.source_config import ClassByLabel
from lawc.db.models import Source, Work
from lawc.runs.replay import fixtures_of
from lawc.vocabulary import DocumentClass


def _db_conftest() -> ModuleType:
    path = Path(__file__).resolve().parents[1] / "db" / "conftest.py"
    spec = importlib.util.spec_from_file_location("lawc_tests_collectors_db_fixtures", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_db = _db_conftest()
postgres_available = _db.postgres_available
template_database = _db.template_database
database_url = _db.database_url
engine = _db.engine
session = _db.session

RECORDED = Path(__file__).resolve().parent / "eu_cellar" / "recorded"
OJ_ACTS = "sparql-scope-2026-12-17-metadata.json"
LEGISLATION, PUBLICATION = DocumentClass.LEGISLATION, DocumentClass.PUBLICATION
NEW = {
    NormalizedExpression: {
        "first_seen", "extent", "source_changed_on", "state", "state_since", "page_url"
    },
    NormalizedProvision: {"kind", "extent", "source_changed_on", "state"},
}  # fmt: skip


@pytest.mark.parametrize("key", ["nl_bwb", "nl_op", "eu_cellar"])
def test_the_sources_of_before_give_none_of_the_new_fields(key: str) -> None:
    """So nothing of theirs is written again, and no event comes of it. Each work has a class."""
    source = load_source_package(Path(__file__).resolve().parents[2] / "src/lawc/collectors" / key)
    assert (source.config.extents, source.config.provision_kinds) == ({}, ())
    collector = source.create()
    classes: Counter[DocumentClass | None] = Counter()
    for fixture in fixtures_of(source):
        expected: Any = fixture.expected()
        if "parse_error" in expected:
            continue
        document = collector.parse(fixture.raw_snapshot())
        for part in (document.expression, *document.provisions):
            given = {name for name in NEW[type(part)] if getattr(part, name) not in (None, False)}
            assert given == set(), fixture.name
            assert not NEW[type(part)] & part.model_dump(mode="json").keys(), fixture.name
        classes[class_of(source.config, document.work.type, document.work.metadata)] += 1
    assert classes and None not in classes


def _golden(source: RegisteredSource, name: str) -> tuple[str, Mapping[str, Any]]:
    """The type and the metadata that the reader gives to the work in a golden file."""
    (fixture,) = (one for one in fixtures_of(source) if one.name == name)
    work = source.create().parse(fixture.raw_snapshot()).work
    return work.type, work.metadata


DIRECTIVE = "dc3cfdf8-778e-11ee-99ba-01aa75ed71a1"  # Directive (EU) 2023/2413


def _recorded_oj_act(cellar_id: str, *without: str) -> tuple[str, Mapping[str, Any]]:
    """The same of an act in CELLAR's recorded answer, from which some fields can be left out: no
    golden file is an Official Journal act of sector 3."""
    rows = eu_cellar_sparql.parse_select((RECORDED / OJ_ACTS).read_bytes())
    answer = eu_cellar_sparql.group_metadata(rows)[cellar_id]
    metadata = {name: values for name, values in answer.items() if name not in without}
    cls = classify(cellar_id, metadata).cls
    assert cls is not None
    return cls, _work_metadata(cls, metadata)


def test_the_labels_of_real_documents_decide_their_class() -> None:
    """A label that is misspelt in `source.toml` is never found, and then every document of the
    type is `otherwise`."""
    registry = Registry.discover()
    op, cellar = registry.get("nl_op"), registry.get("eu_cellar")
    for source, work_type, (found_type, metadata), expected in (
        (op, "staatscourant", _golden(op, "stcrt_stop_regeling"), LEGISLATION),
        (op, "staatscourant", _golden(op, "stcrt_insolventies"), PUBLICATION),
        (cellar, "official-journal-act", _recorded_oj_act(DIRECTIVE), LEGISLATION),
        (cellar, "official-journal-act", _golden(cellar, "oj_c_notice_en"), PUBLICATION),
    ):
        assert found_type == work_type
        assert class_of(source.config, work_type, metadata) is expected, (source.key, expected)


def test_a_directive_without_its_sector_is_legislation() -> None:
    """The CELEX number 32023L2413 begins with the sector."""
    config = Registry.discover().get("eu_cellar").config
    work_type, metadata = _recorded_oj_act(DIRECTIVE, "sector")
    assert metadata == _recorded_oj_act(DIRECTIVE)[1]
    assert class_of(config, work_type, metadata) is LEGISLATION
    # Without both nothing says what it is.
    assert "sector" not in _recorded_oj_act(DIRECTIVE, "sector", "celex")[1]


def _source(key: str, toy: RegisteredSource, **classes: Any) -> RegisteredSource:
    return replace(toy, key=key, config=toy.config.model_copy(update={"classes": classes}))


def _by(label: str, starts_with: str) -> ClassByLabel:
    return ClassByLabel(
        label=("labels", label), starts_with=starts_with, then=LEGISLATION, otherwise=PUBLICATION
    )


async def test_both_forms_of_the_rule_give_the_same_class(
    session: AsyncSession, toy: RegisteredSource
) -> None:
    sources = [
        _source(
            "one",
            toy,
            act=LEGISLATION,
            notice=_by("rubriek", "algemeen verbindend"),
            percent=_by("rubriek", "50% of_"),
            number=_by("rubriek", "5"),
            same=ClassByLabel(
                label=("labels", "rubriek"),
                starts_with="a",
                then=DocumentClass.GUIDANCE,
                otherwise=DocumentClass.GUIDANCE,
            ),
            rules=DocumentClass.REGULATOR_RULES,
        ),
        _source("two", toy, act=PUBLICATION),
    ]
    labels: list[dict[str, Any]] = [
        {"labels": {"rubriek": value}}
        for value in (
            "algemeen verbindend voorschrift", "algemeen verbindend", "Algemeen verbindend",
            "een algemeen verbindend", "algemeen", "", "50% of_x", "50% ofx", "50 of_x", "a", None,
            50, ["50% of_"], {"a": "a"},
        )
    ]  # fmt: skip
    labels += [{}, {"labels": None}, {"labels": "algemeen verbindend"}, {"labels": {"other": "a"}}]
    for name in ("one", "two", "three"):
        session.add(Source(key=name, name=name, jurisdiction="XX"))
    await session.flush()
    ids = {key: id_ for id_, key in await session.execute(select(Source.id, Source.key))}
    for name in ("one", "two", "three"):
        for kind in ("act", "notice", "percent", "number", "same", "rules", "unknown"):
            session.add_all(
                Work(
                    source_id=ids[name],
                    jurisdiction="XX",
                    native_id=f"{kind}-{number}",
                    type=kind,
                    source_metadata=metadata,
                )
                for number, metadata in enumerate(labels)
            )
    await session.flush()

    of_source = {ids[source.key]: source.config for source in sources}
    expected = {
        work.id: class_of(of_source[work.source_id], work.type, work.source_metadata)
        for work in await session.scalars(select(Work))
        if work.source_id in of_source
    }
    found: dict[int, DocumentClass] = {}
    for wanted in DocumentClass:
        for work_id in await session.scalars(select(Work.id).where(has_class(sources, wanted))):
            assert work_id not in found, "a work has one class at most"
            found[work_id] = wanted
    assert found == {work: of for work, of in expected.items() if of is not None}
    assert Counter(found.values()).keys() == set(DocumentClass)
    assert None in expected.values()
    nothing = select(Work.id).where(has_class([], LEGISLATION))
    assert (await session.scalars(nothing)).all() == []


def test_the_class_by_a_label(toy: RegisteredSource) -> None:
    """Written out, so that the two forms cannot be wrong together."""
    config = _source("one", toy, notice=_by("rubriek", "50% of_"), act=LEGISLATION).config
    for label, expected in (
        ({"labels": {"rubriek": "50% of_more"}}, LEGISLATION),
        ({"labels": {"rubriek": "50% ofxmore"}}, PUBLICATION),
        ({"labels": {"rubriek": "500 of_more"}}, PUBLICATION),
        ({"labels": {"rubriek": ["50% of_"]}}, PUBLICATION),
        ({"labels": {}}, PUBLICATION),
        ({}, PUBLICATION),
    ):
        assert class_of(config, "notice", label) is expected, label
    assert class_of(config, "act", {}) is LEGISLATION
    assert class_of(config, "other", {}) is None

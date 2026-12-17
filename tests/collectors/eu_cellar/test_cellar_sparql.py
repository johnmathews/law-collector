"""SPARQL queries and answers (`sparql.py`): the metadata batch, the sweep, the day slice
and the scoped backfill's parts."""

import json
from datetime import UTC, date, datetime

import pytest

from lawc.collectors.base import ParseError
from lawc.collectors.eu_cellar.sparql import (
    ACTS_IN_FORCE,
    CELLAR_URI,
    CONSOLIDATED_IN_FORCE,
    METADATA_ROW_CAP,
    OJ_BY_DATE,
    PREFIXES,
    SCOPE,
    ScopePart,
    group_metadata,
    metadata_query,
    modified_query,
    parse_select,
    parse_work_list,
    scope_count_query,
    scoped_query,
)

GDPR = "3e485e15-11bd-11e6-ba9a-01aa75ed71a1"
NOTICE = "642e787c-f503-11f1-a9c0-01aa75ed71a1"


def _answer(rows: list[dict[str, str]]) -> bytes:
    bindings = [{k: {"type": "literal", "value": v} for k, v in row.items()} for row in rows]
    return json.dumps({"head": {"vars": []}, "results": {"bindings": bindings}}).encode()


def test_the_metadata_query_names_each_work_by_its_cellar_uri() -> None:
    query = metadata_query([GDPR, NOTICE])
    assert f"cellar:{GDPR}" in query
    assert f"cellar:{NOTICE}" in query
    assert "PREFIX cellar: <http://publications.europa.eu/resource/cellar/>" in query
    for key in ("celex", "eli", "date_consolidated", "based_on_eli", "title", "format"):
        assert f'"{key}"' in query


def test_the_metadata_query_is_distinct_and_capped() -> None:
    """Fold-in: no duplicate rows, and a row cap the collector checks the answer against."""
    query = metadata_query([GDPR, NOTICE])
    assert "SELECT DISTINCT ?work ?k ?v WHERE" in query
    assert query.rstrip().endswith(f"LIMIT {METADATA_ROW_CAP}")
    assert metadata_query([GDPR], limit=7).rstrip().endswith("LIMIT 7")


def test_the_metadata_query_refuses_anything_but_a_cellar_uuid() -> None:
    with pytest.raises(ValueError, match="CELLAR id"):
        metadata_query(["x> } DROP ALL { <y"])


def test_the_sweep_query_covers_the_three_classes_and_a_half_open_window() -> None:
    query = modified_query(
        datetime(2026, 12, 11, tzinfo=UTC), datetime(2026, 12, 12, tzinfo=UTC), after=NOTICE
    )
    assert "cdm:act_consolidated" in query
    assert "cdm:official-journal-act" in query
    assert 'cdm:resource_legal_id_sector "3"' in query
    assert '?modified >= "2026-12-11T00:00:00+00:00"^^xsd:dateTime' in query
    assert '?modified < "2026-12-12T00:00:00+00:00"^^xsd:dateTime' in query
    assert f'FILTER(STR(?work) > "{CELLAR_URI}{NOTICE}")' in query
    assert query.rstrip().endswith("ORDER BY STR(?work) LIMIT 1000")
    assert "OFFSET" not in query


SWEEP_TEXT = """PREFIX cdm: <http://publications.europa.eu/ontology/cdm#>
PREFIX cmr: <http://publications.europa.eu/ontology/cdm/cmr#>
PREFIX rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#>
PREFIX xsd: <http://www.w3.org/2001/XMLSchema#>
PREFIX cellar: <http://publications.europa.eu/resource/cellar/>
SELECT DISTINCT ?work ?modified WHERE {
  { ?work a cdm:act_consolidated }
  UNION { ?work a cdm:official-journal-act }
  UNION { ?work a cdm:resource_legal ; cdm:resource_legal_id_sector "3"^^xsd:string }
  ?work cmr:lastModificationDate ?modified .
  FILTER(?modified >= "2026-12-11T00:00:00+00:00"^^xsd:dateTime && ?modified < "2026-12-12T00:00:00+00:00"^^xsd:dateTime)
  FILTER(STR(?work) > "http://publications.europa.eu/resource/cellar/642e787c-f503-11f1-a9c0-01aa75ed71a1")
} ORDER BY STR(?work) LIMIT 1000"""  # noqa: E501


def test_the_sweep_query_text_is_exactly_as_before_w32() -> None:
    """W32 moved the sweep onto the pager it shares with the scoped routes; the text the
    endpoint receives must not change, byte for byte."""
    query = modified_query(
        datetime(2026, 12, 11, tzinfo=UTC), datetime(2026, 12, 12, tzinfo=UTC), after=NOTICE
    )
    assert query == SWEEP_TEXT


def test_the_sweep_query_without_an_end_or_a_key_is_open() -> None:
    query = modified_query(datetime(2026, 12, 11, tzinfo=UTC), None)
    assert "?modified <" not in query
    assert "STR(?work) >" not in query
    assert "OFFSET" not in query


def test_the_sweep_key_must_be_a_cellar_uuid() -> None:
    with pytest.raises(ValueError, match="CELLAR id"):
        modified_query(datetime(2026, 12, 11, tzinfo=UTC), None, after='x") } DROP ALL { ("')


def test_metadata_rows_group_by_work_and_key_sorted_and_unique() -> None:
    rows = parse_select(
        _answer(
            [
                {
                    "work": f"http://publications.europa.eu/resource/cellar/{GDPR}",
                    "k": "celex",
                    "v": "32016R0679",
                },
                {
                    "work": f"http://publications.europa.eu/resource/cellar/{GDPR}",
                    "k": "title",
                    "v": "FRA|Règlement",
                },
                {
                    "work": f"http://publications.europa.eu/resource/cellar/{GDPR}",
                    "k": "title",
                    "v": "ENG|Regulation",
                },
                {
                    "work": f"http://publications.europa.eu/resource/cellar/{GDPR}",
                    "k": "title",
                    "v": "ENG|Regulation",
                },
            ]
        )
    )
    grouped = group_metadata(rows)
    assert grouped == {
        GDPR: {"celex": ["32016R0679"], "title": ["ENG|Regulation", "FRA|Règlement"]}
    }


def test_the_work_list_reads_uuids_and_modification_times() -> None:
    rows = parse_select(
        _answer(
            [
                {
                    "work": f"http://publications.europa.eu/resource/cellar/{NOTICE}",
                    "modified": "2026-12-11T19:24:17.153+01:00",
                },
                {"work": "http://example.org/not-cellar", "modified": "2026-12-11T19:24:17+01:00"},
            ]
        )
    )
    assert parse_work_list(rows) == [
        (NOTICE, datetime(2026, 12, 11, 18, 24, 17, 153000, tzinfo=UTC))
    ]


@pytest.mark.parametrize(
    "body", [b"<html>busy</html>", b'{"head": {}}', b'{"results": {"bindings": [1]}}']
)
def test_anything_but_a_select_answer_is_refused(body: bytes) -> None:
    with pytest.raises(ParseError, match="SPARQL"):
        parse_select(body)


# --- the scoped backfill (W32) ------------------------------------------------------- #

FROM, TO = date(2024, 12, 17), date(2026, 12, 17)


def test_the_scope_is_built_from_named_parts() -> None:
    """Everything in force, and two years of the OJ: one more part is one more entry."""
    assert [part.name for part in SCOPE] == [
        "consolidated_in_force",
        "acts_in_force",
        "oj_by_date",
    ]
    assert SCOPE == (CONSOLIDATED_IN_FORCE, ACTS_IN_FORCE, OJ_BY_DATE)
    assert len({part.name for part in SCOPE}) == len(SCOPE)
    assert not CONSOLIDATED_IN_FORCE.windowed
    assert not ACTS_IN_FORCE.windowed
    assert OJ_BY_DATE.windowed


def test_consolidations_in_force_go_by_their_base_act_and_ignore_the_window() -> None:
    query = scoped_query(CONSOLIDATED_IN_FORCE, FROM, TO)
    assert "?work a cdm:act_consolidated" in query
    assert "cdm:resource_legal_id_celex ?celex" in query  # a consolidation with a CELEX
    assert "cdm:act_consolidated_based_on_resource_legal ?base" in query
    assert "?base cdm:resource_legal_in-force ?in_force" in query
    assert 'FILTER(STR(?in_force) IN ("1", "true"))' in query
    assert "?work cdm:resource_legal_in-force" not in query  # consolidations carry none
    assert "2024-12-17" not in query
    assert "2026-12-17" not in query
    assert scoped_query(CONSOLIDATED_IN_FORCE, date(2000, 1, 1), date(2000, 1, 2)) == query


def test_acts_in_force_are_those_no_collected_consolidation_covers() -> None:
    """A sector-3 act in force whose base-act series has a consolidation with a CELEX
    comes through its consolidations; one whose consolidations all lack a CELEX (they are
    not collected) is taken itself."""
    query = scoped_query(ACTS_IN_FORCE, FROM, TO)
    assert "?work a cdm:resource_legal ;" in query
    assert 'cdm:resource_legal_id_sector "3"^^xsd:string ;' in query
    assert "cdm:resource_legal_in-force ?in_force ." in query
    assert 'FILTER(STR(?in_force) IN ("1", "true"))' in query
    not_exists = query[query.index("FILTER NOT EXISTS {") :]
    assert "?consolidation a cdm:act_consolidated ;" in not_exists
    assert "cdm:resource_legal_id_celex ?consolidation_celex ;" in not_exists
    assert "cdm:act_consolidated_based_on_resource_legal ?work ." in not_exists


def test_only_a_consolidation_classify_would_collect_covers_an_act() -> None:
    """The acts part is the exact complement of the consolidation part's collected works:
    a consolidation covers its base act only with a CELEX, exactly one base act with a
    CELEX (classify's `no_base_act`), and Formex or XHTML in nl, en, de or fr (its
    `no_text_language`), in the very terms the metadata query uses."""
    query = scoped_query(ACTS_IN_FORCE, FROM, TO)
    covered = query[query.index("FILTER NOT EXISTS {") :]
    assert "?work cdm:resource_legal_id_celex ?base_celex ." in covered
    one_base = covered[covered.index("FILTER NOT EXISTS {", 1) :]
    assert "?consolidation cdm:act_consolidated_based_on_resource_legal ?other_base ." in one_base
    assert "?other_base cdm:resource_legal_id_celex ?other_celex ." in one_base
    assert "FILTER(STR(?other_celex) != STR(?base_celex))" in one_base
    assert "?expression cdm:expression_belongs_to_work ?consolidation ;" in covered
    assert "cdm:expression_uses_language ?language ." in covered
    assert "?manifestation cdm:manifestation_manifests_expression ?expression ;" in covered
    assert "cdm:manifestation_type ?type ." in covered
    assert 'STRAFTER(STR(?language), "language/") IN ("NLD", "ENG", "DEU", "FRA")' in covered
    assert 'STR(?type) IN ("fmx4", "xhtml")' in covered
    assert "2024-12-17" not in query
    assert scoped_query(ACTS_IN_FORCE, date(2000, 1, 1), date(2000, 1, 2)) == query


def test_oj_acts_go_by_their_date_of_document_inclusive() -> None:
    query = scoped_query(OJ_BY_DATE, FROM, TO)
    assert "?work a cdm:official-journal-act" in query
    assert "cdm:work_date_document ?date" in query
    assert '?date >= "2024-12-17"^^xsd:date' in query
    assert '?date <= "2026-12-17"^^xsd:date' in query
    assert "?modified >=" not in query  # never the last modification (re-ingestion)
    assert "cmr:lastModificationDate ?modified ." not in query


@pytest.mark.parametrize("part", SCOPE, ids=lambda part: part.name)
def test_each_part_pages_by_key_exactly_as_the_sweep(part: ScopePart) -> None:
    first = scoped_query(part, FROM, TO)
    assert first.startswith(PREFIXES + "SELECT DISTINCT ?work ?modified WHERE {")
    assert "OPTIONAL { ?work cmr:lastModificationDate ?modified }" in first
    assert "STR(?work) >" not in first
    assert first.rstrip().endswith("ORDER BY STR(?work) LIMIT 1000")
    assert "OFFSET" not in first
    after = scoped_query(part, FROM, TO, after=NOTICE)
    assert f'FILTER(STR(?work) > "{CELLAR_URI}{NOTICE}")' in after
    assert after.rstrip().endswith("ORDER BY STR(?work) LIMIT 1000")
    sweep = modified_query(datetime(2026, 12, 11, tzinfo=UTC), None, after=NOTICE)
    key = f'FILTER(STR(?work) > "{CELLAR_URI}{NOTICE}")\n}} ORDER BY STR(?work) LIMIT 1000'
    assert after.endswith(key)
    assert sweep.endswith(key)
    with pytest.raises(ValueError, match="CELLAR id"):
        scoped_query(part, FROM, TO, after='x") } DROP ALL { ("')


def test_the_count_query_counts_distinct_works_of_the_parts_together() -> None:
    query = scope_count_query(SCOPE, FROM, TO)
    assert "SELECT (COUNT(DISTINCT ?work) AS ?works) WHERE {" in query
    assert "UNION" in query
    for part in SCOPE:
        assert part.where(FROM, TO) in query
    assert "LIMIT" not in query
    alone = scope_count_query([OJ_BY_DATE], FROM, TO)
    assert OJ_BY_DATE.where(FROM, TO) in alone
    assert "UNION" not in alone

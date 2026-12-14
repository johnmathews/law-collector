"""SPARQL queries and answers (`sparql.py`): the metadata batch, the sweep and the day slice."""

import json
from datetime import UTC, datetime

import pytest

from lawc.collectors.base import ParseError
from lawc.collectors.eu_cellar.sparql import (
    group_metadata,
    metadata_query,
    modified_query,
    parse_select,
    parse_work_list,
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


def test_the_metadata_query_refuses_anything_but_a_cellar_uuid() -> None:
    with pytest.raises(ValueError, match="CELLAR id"):
        metadata_query(["x> } DROP ALL { <y"])


def test_the_sweep_query_covers_the_three_classes_and_a_half_open_window() -> None:
    query = modified_query(
        datetime(2026, 12, 11, tzinfo=UTC), datetime(2026, 12, 12, tzinfo=UTC), offset=2000
    )
    assert "cdm:act_consolidated" in query
    assert "cdm:official-journal-act" in query
    assert 'cdm:resource_legal_id_sector "3"' in query
    assert '?modified >= "2026-12-11T00:00:00+00:00"^^xsd:dateTime' in query
    assert '?modified < "2026-12-12T00:00:00+00:00"^^xsd:dateTime' in query
    assert "ORDER BY ?work" in query
    assert "LIMIT 1000 OFFSET 2000" in query


def test_the_sweep_query_without_an_end_is_open() -> None:
    query = modified_query(datetime(2026, 12, 11, tzinfo=UTC), None)
    assert "?modified <" not in query
    assert "OFFSET 0" in query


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

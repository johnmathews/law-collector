"""Which works the collector takes, in which languages (`classify.py`), on recorded metadata.

The metadata is CELLAR's SPARQL answer of 2026-12-14 for the works of the recorded feed
page of 2026-12-11 (`recorded/sparql-metadata-2026-12-11-p1.json`).
"""

from pathlib import Path

import pytest

from lawc.collectors.eu_cellar.classify import (
    ACT_CONSOLIDATED,
    OJ_ACT,
    RESOURCE_LEGAL,
    bucket,
    classify,
)
from lawc.collectors.eu_cellar.sparql import group_metadata, parse_select

RECORDED = Path(__file__).resolve().parent / "recorded"
META = group_metadata(parse_select((RECORDED / "sparql-metadata-2026-12-11-p1.json").read_bytes()))
FOUR = {"nl": "fmx4", "en": "fmx4", "de": "fmx4", "fr": "fmx4"}


@pytest.mark.parametrize(
    ("cellar_id", "cls", "languages"),
    [
        ("642e787c-f503-11f1-a9c0-01aa75ed71a1", OJ_ACT, FOUR),  # OJ C, C/2026/6591
        ("64dfc71d-f503-11f1-a9c0-01aa75ed71a1", OJ_ACT, FOUR),  # OJ C, C/2026/6536
        ("7091b475-f503-11f1-a9c0-01aa75ed71a1", OJ_ACT, {"de": "fmx4"}),  # OJ L corrigendum
        ("7218f8a8-f40c-11f1-a9c0-01aa75ed71a1", ACT_CONSOLIDATED, FOUR),
        ("ba6f5a80-40a0-11f0-b9f2-01aa75ed71a1", ACT_CONSOLIDATED, FOUR),  # valid from 2030
    ],
)
def test_works_in_scope_get_their_class_and_text_languages(
    cellar_id: str, cls: str, languages: dict[str, str]
) -> None:
    result = classify(cellar_id, META[cellar_id])
    assert result.cls == cls
    assert result.skip_reason is None
    assert result.languages == languages


def test_a_sector_3_act_outside_the_act_by_act_oj_is_resource_legal() -> None:
    meta = {
        "type": [
            "http://publications.europa.eu/ontology/cdm#legislation_secondary",
            "http://publications.europa.eu/ontology/cdm#resource_legal",
        ],
        "sector": ["3"],
        "celex": ["32016R0679"],
        "format": ["ENG|fmx4", "ENG|xhtml", "NLD|xhtml"],
    }
    result = classify("3e485e15-11bd-11e6-ba9a-01aa75ed71a1", meta)
    assert result.cls == RESOURCE_LEGAL
    assert result.languages == {"en": "fmx4", "nl": "xhtml"}  # Formex first, else XHTML


@pytest.mark.parametrize(
    ("cellar_id", "reason", "label"),
    [
        ("526a311c-f320-11f1-a9c0-01aa75ed71a1", "out_of_scope_class", "other"),
        ("a54a1509-f31e-11f1-a9c0-01aa75ed71a1", "out_of_scope_class", "other"),
        # a consolidation CELLAR keeps without a CELEX: a production variant
        ("81712fb8-f422-11f1-a9c0-01aa75ed71a1", "no_celex", "act_consolidated"),
    ],
)
def test_works_out_of_scope_are_skipped_with_a_reason(
    cellar_id: str, reason: str, label: str
) -> None:
    result = classify(cellar_id, META[cellar_id])
    assert result.cls is None
    assert result.skip_reason == reason
    assert result.bucket == label
    assert result.languages == {}


@pytest.mark.parametrize("base", [[], ["32014R0833", "32014R0960"]])
def test_a_consolidation_without_exactly_one_base_act_is_skipped(base: list[str]) -> None:
    """Its series is named after its base act; without one (or with two) it has none."""
    meta = dict(META["7218f8a8-f40c-11f1-a9c0-01aa75ed71a1"])
    meta["based_on_celex"] = base
    result = classify("7218f8a8-f40c-11f1-a9c0-01aa75ed71a1", meta)
    assert (result.cls, result.skip_reason, result.bucket) == (
        None,
        "no_base_act",
        ACT_CONSOLIDATED,
    )


def test_a_work_without_text_in_the_four_languages_is_skipped() -> None:
    meta = dict(META["642e787c-f503-11f1-a9c0-01aa75ed71a1"])
    meta["format"] = []
    result = classify("642e787c-f503-11f1-a9c0-01aa75ed71a1", meta)
    assert result.skip_reason == "no_text_language"
    assert result.bucket == OJ_ACT


@pytest.mark.parametrize(
    ("classes", "label"),
    [
        ({"procurement_public"}, "procurement"),
        ({"container_case-law", "container_work"}, "case-law"),
        ({"resource_legal", "summary", "summary_case-law"}, "case-law"),
        ({"act_preparatory", "act_preparatory_council", "resource_legal"}, "preparatory"),
        ({"monograph", "publication_general"}, "publication"),
        ({"signature_digital"}, "signature"),
        ({"act_consolidated", "resource_legal"}, ACT_CONSOLIDATED),
        ({"official-journal-act", "resource_legal"}, OJ_ACT),
        ({"whoiswho_dataset", "work_dataset"}, "other"),
    ],
)
def test_pin_skip_buckets_form_a_small_fixed_label_set(classes: set[str], label: str) -> None:
    assert bucket(classes) == label

"""The OJ pairing key (W38): how `lawc reparse` pairs a stored Formex ZIP with a reference.

A stored file's key comes from its Formex member names (`L_202601695NL.002601.fmx.tif`
is `L/2026/1695|NL`); a reference's from its SPARQL metadata (`oj_reference`, the series
from `oj_collection` when the reference lacks it) and its language. Both sides drop the
number's leading zeros. Pre-2023 issue naming (`L_2006367EN...`) gives no key.
"""

import io
import zipfile
from pathlib import Path

import pytest
from pydantic import JsonValue

from lawc.collectors.base import DocRef
from lawc.collectors.eu_cellar.collector import EuCellarCollector
from lawc.collectors.registry import load_source_package
from lawc.runs.reparse import PairsStoredSnapshots
from lawc.runs.replay import FixtureMeta

FIXTURES = Path(__file__).resolve().parents[3] / "src/lawc/collectors/eu_cellar/fixtures"
OJ_L = "http://publications.europa.eu/resource/authority/document-collection/OJ-L"
OJ_C = "http://publications.europa.eu/resource/authority/document-collection/OJ-C"


@pytest.fixture
def collector() -> EuCellarCollector:
    made = load_source_package(FIXTURES.parent).create()
    assert isinstance(made, EuCellarCollector)
    return made


def zipped(*names: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name in names:
            archive.writestr(name, b"<x/>")
    return buffer.getvalue()


def ref(metadata: dict[str, JsonValue], language: str | None = "nl") -> DocRef:
    return DocRef(
        native_id="w",
        url="http://publications.europa.eu/resource/cellar/w",
        expression_native_id=f"w.{language}",
        language=language,
        hints={"metadata": metadata},
    )


def test_the_collector_pairs_stored_snapshots(collector: EuCellarCollector) -> None:
    assert isinstance(collector, PairsStoredSnapshots)
    assert collector.stored_snapshot_media_type == "application/zip"


def test_a_formex_zip_keys_on_series_year_number_and_language(
    collector: EuCellarCollector,
) -> None:
    body = zipped(
        "L_202601695NL.000101.fmx.xml",
        "L_202601695NL.002601.fmx.tif",
        "L_202601695NL.doc.fmx.xml",
    )
    assert collector.stored_snapshot_key(body) == "L/2026/1695|NL"


def test_the_recorded_oj_c_notices_key_and_match_their_references(
    collector: EuCellarCollector,
) -> None:
    for case, key in (("oj_c_notice_en", "C/2026/6591|EN"), ("oj_c_notice_nl", "C/2026/6591|NL")):
        body = (FIXTURES / f"{case}.raw.zip").read_bytes()
        meta = FixtureMeta.model_validate_json((FIXTURES / f"{case}.meta.json").read_bytes())
        assert collector.stored_snapshot_key(body) == key
        assert collector.ref_snapshot_key(meta.ref) == key


def test_pre_2023_issue_naming_gives_no_key(collector: EuCellarCollector) -> None:
    body = (FIXTURES / "formex03_regulation_en.raw.zip").read_bytes()  # L_2006367EN...
    assert collector.stored_snapshot_key(body) is None
    assert collector.stored_snapshot_key(zipped("L_2006367NL.01003301.xml")) is None


@pytest.mark.parametrize(
    "body",
    [
        b"<html>not a zip</html>",
        b"PK\x03\x04 broken",
        zipped("CL2016R0679EN0000020.0001.xml"),  # a consolidation: no OJ key
        zipped("L_202601695NL.000101.fmx.xml", "L_202601696NL.000101.fmx.xml"),  # two acts
    ],
)
def test_no_key_without_exactly_one_oj_act(collector: EuCellarCollector, body: bytes) -> None:
    assert collector.stored_snapshot_key(body) is None


def test_a_reference_keys_on_its_oj_reference_and_language(
    collector: EuCellarCollector,
) -> None:
    assert collector.ref_snapshot_key(ref({"oj_reference": ["L/2026/1695"]})) == "L/2026/1695|NL"
    assert (
        collector.ref_snapshot_key(ref({"oj_reference": ["C/2026/06591"]}, "en"))
        == "C/2026/6591|EN"
    )


def test_a_reference_without_its_series_takes_it_from_the_collection(
    collector: EuCellarCollector,
) -> None:
    found = ref({"oj_reference": ["2026/1566"], "oj_collection": [OJ_L]})
    assert collector.ref_snapshot_key(found) == "L/2026/1566|NL"
    found = ref({"oj_reference": ["2026/1566"], "oj_collection": [OJ_C]})
    assert collector.ref_snapshot_key(found) == "C/2026/1566|NL"


@pytest.mark.parametrize(
    ("metadata", "language"),
    [
        ({}, "nl"),
        ({"oj_reference": []}, "nl"),
        ({"oj_reference": ["2026/1566"]}, "nl"),  # no series and no collection
        ({"oj_reference": ["2026/1566"], "oj_collection": ["http://x/other"]}, "nl"),
        ({"oj_reference": ["L/2026/x"]}, "nl"),
        ({"oj_reference": ["L/2026/1695"]}, None),
    ],
)
def test_a_reference_without_what_the_key_needs_gives_none(
    collector: EuCellarCollector, metadata: dict[str, JsonValue], language: str | None
) -> None:
    assert collector.ref_snapshot_key(ref(metadata, language)) is None
    assert collector.ref_snapshot_key(DocRef(native_id="w", url="http://x/w")) is None


def test_the_stored_reference_names_the_format_of_the_stored_file(
    collector: EuCellarCollector,
) -> None:
    meta = FixtureMeta.model_validate_json((FIXTURES / "oj_c_notice_xhtml.meta.json").read_bytes())
    fmx = meta.ref.model_copy(update={"hints": {**meta.ref.hints, "format": "fmx4"}})
    xhtml = (FIXTURES / "oj_c_notice_xhtml.raw.xhtml").read_bytes()
    stored = collector.stored_snapshot_ref(fmx, xhtml)
    assert stored.hints["format"] == "xhtml"
    assert stored.accept == "application/xhtml+xml"
    zipped_ref = collector.stored_snapshot_ref(stored, zipped("L_202601695NL.doc.fmx.xml"))
    assert zipped_ref.hints["format"] == "fmx4"
    assert zipped_ref.accept == "application/zip;mtype=fmx4"


@pytest.mark.parametrize(
    ("metadata", "reason"),
    [
        (
            {"oj_reference": ["L/2026/1695", "L/2026/1696"]},
            "several OJ references: L/2026/1695, L/2026/1696",
        ),
        (
            {"oj_reference": ["2026/1566"], "oj_collection": [OJ_C, OJ_L]},
            "several OJ collections: OJ-C, OJ-L",
        ),
        (
            {"oj_reference": ["L/2026/1566"], "oj_collection": [OJ_C, OJ_L]},
            "several OJ collections: OJ-C, OJ-L",
        ),
    ],
)
def test_a_reference_naming_several_acts_has_no_key_and_says_why(
    collector: EuCellarCollector, metadata: dict[str, JsonValue], reason: str
) -> None:
    found = ref(metadata)
    assert collector.ref_snapshot_key(found) is None
    assert collector.ref_snapshot_ambiguity(found) == reason


def test_a_repeated_reference_is_one_and_a_plain_reference_is_not_ambiguous(
    collector: EuCellarCollector,
) -> None:
    found = ref({"oj_reference": ["L/2026/1695", "L/2026/1695"], "oj_collection": [OJ_L, OJ_L]})
    assert collector.ref_snapshot_key(found) == "L/2026/1695|NL"
    assert collector.ref_snapshot_ambiguity(found) is None
    assert collector.ref_snapshot_ambiguity(ref({})) is None


@pytest.mark.parametrize(
    "references",
    [
        ["L/2026/1695", "2026/1695"],  # the series from the collection makes them one
        ["2026/1695", "L/2026/01695"],  # ... and leading zeros go
    ],
)
def test_references_with_and_without_the_series_are_one_reference(
    collector: EuCellarCollector, references: list[JsonValue]
) -> None:
    found = ref({"oj_reference": references, "oj_collection": [OJ_L]})
    assert collector.ref_snapshot_ambiguity(found) is None
    assert collector.ref_snapshot_key(found) == "L/2026/1695|NL"


def test_references_still_naming_two_acts_once_normalised_are_ambiguous(
    collector: EuCellarCollector,
) -> None:
    found = ref({"oj_reference": ["2026/1695", "L/2026/1696"], "oj_collection": [OJ_L]})
    assert collector.ref_snapshot_key(found) is None
    assert (
        collector.ref_snapshot_ambiguity(found) == "several OJ references: L/2026/1695, L/2026/1696"
    )
    other_series = ref({"oj_reference": ["2026/1695", "L/2026/1695"], "oj_collection": [OJ_C]})
    assert collector.ref_snapshot_ambiguity(other_series) == (
        "several OJ references: C/2026/1695, L/2026/1695"
    )

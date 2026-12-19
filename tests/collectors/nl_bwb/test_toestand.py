"""The BWB-toestand parser: work, expression and provisions from recorded toestand files.

The golden replay (tests/collectors/test_contract.py) compares every field of every
fixture; these tests pin the rules behind those values, so a failure says which rule broke.
"""

import dataclasses
from datetime import date
from typing import Any

import pytest

from lawc.collectors.base import NormalizedDocument, ParseError, RawSnapshot
from lawc.collectors.nl_bwb.toestand import parse_toestand
from lawc.collectors.registry import RegisteredSource
from lawc.runs.replay import fixtures_of


def raw_of(source: RegisteredSource, case: str, **hints: Any) -> RawSnapshot:
    """The fixture's raw snapshot; keyword arguments replace (None: remove) ref hints."""
    [fixture] = [f for f in fixtures_of(source) if f.name == case]
    raw = fixture.raw_snapshot()
    if not hints:
        return raw
    merged = {**raw.ref.hints, **hints}
    merged = {key: value for key, value in merged.items() if value is not None}
    return dataclasses.replace(raw, ref=raw.ref.model_copy(update={"hints": merged}))


def parse(source: RegisteredSource, case: str, **hints: Any) -> NormalizedDocument:
    return source.create().parse(raw_of(source, case, **hints))


def provision(document: NormalizedDocument, path: str) -> Any:
    [found] = [p for p in document.provisions if p.path == path]
    return found


# --- provisions ------------------------------------------------------------------------ #


def test_each_article_is_one_provision_under_its_bwb_path(nl_bwb: RegisteredSource) -> None:
    grondwet = parse(nl_bwb, "grondwet")
    articles = [p for p in grondwet.provisions if "Artikel" in p.path]
    assert len(articles) == 177
    assert articles[0].path == "/Artikel"
    assert articles[1].path == "/Hoofdstuk1/Artikel1"
    assert len(parse(nl_bwb, "bw1").provisions) == 623


def test_containers_and_members_are_not_provisions(nl_bwb: RegisteredSource) -> None:
    paths = [p.path for p in parse(nl_bwb, "bw1").provisions]
    assert "/Boek1/Titeldeel1" not in paths
    assert not [path for path in paths if "/Lid" in path]
    assert all(path.split("/")[-1].startswith("Artikel") for path in paths)


def test_number_heading_and_text_come_from_kop_and_body(nl_bwb: RegisteredSource) -> None:
    grondwet = parse(nl_bwb, "grondwet")
    general = provision(grondwet, "/Artikel")
    assert (general.number, general.heading) == (None, "Algemene bepaling")
    assert general.text == "De Grondwet waarborgt de grondrechten en de democratische rechtsstaat."
    article1 = provision(grondwet, "/Hoofdstuk1/Artikel1")
    assert (article1.number, article1.heading) == ("1", None)
    assert article1.text.startswith("Allen die zich in Nederland bevinden, worden in gelijke")
    assert article1.text.endswith("op welke grond dan ook, is niet toegestaan.")


def test_members_keep_their_number_one_per_line(nl_bwb: RegisteredSource) -> None:
    article1 = provision(parse(nl_bwb, "bw1"), "/Boek1/Titeldeel1/Artikel1")
    assert article1.text == (
        "1 Allen die zich in Nederland bevinden, zijn vrij en bevoegd tot het genot van de "
        "burgerlijke rechten.\n"
        "2 Persoonlijke dienstbaarheden, van welke aard of onder welke benaming ook, worden "
        "niet geduld."
    )


def test_metadata_never_leaks_into_text(nl_bwb: RegisteredSource) -> None:
    for case in ("grondwet", "bw1", "treaty", "closed_later"):
        for item in parse(nl_bwb, case).provisions:
            assert "jci1" not in item.text, (case, item.path)
            assert "Stb.19" not in item.text, (case, item.path)
            assert "28-05-1969" not in item.text, (case, item.path)


def test_a_repealed_article_stays_with_its_editorial_text(nl_bwb: RegisteredSource) -> None:
    repealed = provision(parse(nl_bwb, "bw1"), "/Boek1/Titeldeel4/Afdeling5/Artikel20h")
    assert (repealed.number, repealed.text) == ("20h", "Vervallen")


def test_the_preamble_is_a_provision(nl_bwb: RegisteredSource) -> None:
    preamble = provision(parse(nl_bwb, "regulation_latest"), "/Aanhef")
    lines = preamble.text.split("\n")
    assert lines[0] == "De Minister van Defensie"
    assert lines[1].startswith("Gelet op de artikelen 60a, 60c en 117 van het Algemeen")
    assert lines[-1] == "De Minister van Defensie"


def test_treaty_texts_preambles_closing_and_tables(nl_bwb: RegisteredSource) -> None:
    treaty = parse(nl_bwb, "treaty")
    paths = [p.path for p in treaty.provisions]
    assert {"/Verdrag/Verdragtekst_1/Aanhef", "/Verdrag/Verdragtekst_3/Aanhef"} <= set(paths)
    assert "/Verdrag/Verdragtekst_1/SlotformulierEnOndertekening" in paths
    tariffs = provision(treaty, "/Verdrag/Verdragtekst_4/Tekst")
    assert " | " in tariffs.text
    assert len(paths) == len(set(paths)) == 236 + 3 + 1 + 1
    assert treaty.work.type == "verdrag"


# --- work and expression --------------------------------------------------------------- #


def test_work_identity_type_and_aliases(nl_bwb: RegisteredSource) -> None:
    work = parse(nl_bwb, "closed_later").work
    assert (work.jurisdiction, work.native_id, work.type) == ("NL", "BWBR0051895", "zbo")
    assert {(a.scheme, a.value) for a in work.aliases} == {
        ("bwb", "BWBR0051895"),
        ("juriconnect", "jci1.3:c:BWBR0051895"),
    }


def test_expression_dates_come_from_the_file_and_the_manifest(nl_bwb: RegisteredSource) -> None:
    expression = parse(nl_bwb, "closed_later").expression
    assert expression.native_id == "BWBR0051895_2025-12-05_0"
    assert expression.valid_from == date(2025, 12, 5)
    # The manifest's einddatum 2026-12-04 is inclusive; the model's valid_to is not.
    assert expression.valid_to == date(2026, 12, 5)
    assert expression.metadata["einddatum"] == "2026-12-04"
    assert expression.source_declared is True
    assert expression.authoritative is False
    assert expression.language == "nl"
    assert expression.schema_version == "toestand_2016-1"
    assert expression.source_format == "bwb-toestand-xml"
    assert expression.title == (
        "Beleidsregel toetsing erkenningen aan de Wet bevordering integriteitsbeoordelingen "
        "door het openbaar bestuur (Bibob) door de Dienst Wegverkeer"
    )


def test_an_open_einddatum_is_an_open_valid_to(nl_bwb: RegisteredSource) -> None:
    assert parse(nl_bwb, "regulation_latest").expression.valid_to is None


def test_the_same_file_with_a_later_einddatum_differs_only_in_valid_to(
    nl_bwb: RegisteredSource,
) -> None:
    open_ended = parse(nl_bwb, "closed_later", einddatum="9999-12-31")
    closed = parse(nl_bwb, "closed_later")
    assert open_ended.expression.valid_to is None
    assert closed.expression.valid_to == date(2026, 12, 5)
    assert open_ended.provisions == closed.provisions
    assert open_ended.expression.native_id == closed.expression.native_id


def test_versions_of_one_day_get_distinct_native_ids(nl_bwb: RegisteredSource) -> None:
    v0 = parse(nl_bwb, "regulation_v0").expression
    v1 = parse(nl_bwb, "regulation_v1").expression
    assert (v0.native_id, v1.native_id) == (
        "BWBR0039792_2026-08-11_0",
        "BWBR0039792_2026-08-11_1",
    )
    assert v0.valid_from == v1.valid_from == date(2026, 8, 11)


def test_juriconnect_references_are_kept_per_provision(nl_bwb: RegisteredSource) -> None:
    references = parse(nl_bwb, "grondwet").expression.metadata["juriconnect"]
    assert isinstance(references, dict)
    assert references["/Hoofdstuk1/Artikel1"] == "jci1.3:c:BWBR0001840&artikel=1"
    assert "/Artikel" not in references  # the unnumbered article has none


# --- refusals --------------------------------------------------------------------------- #


def test_a_reference_without_an_einddatum_is_refused(nl_bwb: RegisteredSource) -> None:
    with pytest.raises(ParseError, match="einddatum"):
        parse(nl_bwb, "regulation_latest", einddatum=None)


def test_an_einddatum_before_the_start_is_refused(nl_bwb: RegisteredSource) -> None:
    with pytest.raises(ParseError, match="before"):
        parse(nl_bwb, "regulation_latest", einddatum="2026-12-01")


def test_a_doctype_is_refused_before_parsing(nl_bwb: RegisteredSource) -> None:
    raw = raw_of(nl_bwb, "regulation_latest")
    bomb = (
        b'<?xml version="1.0"?><!DOCTYPE toestand [<!ENTITY a "aaaaaaaa">'
        b'<!ENTITY b "&a;&a;&a;&a;">]><toestand bwb-id="BWBR1">&b;</toestand>'
    )
    with pytest.raises(ParseError, match="DOCTYPE"):
        nl_bwb.create().parse(RawSnapshot.from_bytes(raw.ref, bomb, **_provenance(raw)))


def test_other_files_are_refused(nl_bwb: RegisteredSource) -> None:
    with pytest.raises(ParseError, match="not a BWB toestand"):
        parse(nl_bwb, "manifest_not_toestand")
    with pytest.raises(ParseError, match="toestand_2099-1"):
        parse(nl_bwb, "unknown_schema")


def test_declared_schema_version_is_a_cheap_sniff(nl_bwb: RegisteredSource) -> None:
    collector = nl_bwb.create()
    assert collector.declared_schema_version(raw_of(nl_bwb, "grondwet")) == "toestand_2016-1"
    assert collector.declared_schema_version(raw_of(nl_bwb, "unknown_schema")) == (
        "toestand_2099-1"
    )
    assert collector.declared_schema_version(raw_of(nl_bwb, "manifest_not_toestand")) is None


# --- schema versions (W35) --------------------------------------------------------------- #


def test_source_toml_lists_both_versions_the_repository_serves(
    nl_bwb: RegisteredSource,
) -> None:
    """The W35 survey found exactly these two; 2015-2 is a strict subset of 2016-1."""
    assert set(nl_bwb.config.schema_versions) == {"toestand_2015-2", "toestand_2016-1"}


def test_a_2015_2_file_parses_under_the_2016_1_rules(nl_bwb: RegisteredSource) -> None:
    document = parse(nl_bwb, "toestand_2015_2")
    expression = document.expression
    assert expression.schema_version == "toestand_2015-2"
    assert expression.native_id == "BWBR0004769_1998-04-01_0"
    assert expression.metadata["xsd"] == (
        "https://repository.officiele-overheidspublicaties.nl/Schema/BWB-toestand/2015-2/xsd/"
        "toestand_2015-2.xsd"
    )
    assert [p.path for p in document.provisions] == [
        "/Aanhef",
        "/Artikel1",
        "/Artikel2",
        "/Artikel3",
        "/Artikel4",
        "/SlotformulierEnOndertekening",
    ]
    assert [p.number for p in document.provisions] == [None, "1", "2", "3", "4", None]
    assert all(p.text for p in document.provisions)


def test_an_unlisted_version_still_fails_to_parse(nl_bwb: RegisteredSource) -> None:
    """The unknown-version check stays the format-drift alarm: a version the source does
    not list is a ParseError, and the run's schema-drift check then quarantines it."""
    raw = raw_of(nl_bwb, "toestand_2015_2")
    with pytest.raises(ParseError, match="declares schema toestand_2015-2, which this parser"):
        parse_toestand(raw, schema_versions={"toestand_2016-1"})
    assert nl_bwb.create().declared_schema_version(raw) == "toestand_2015-2"


def _provenance(raw: RawSnapshot) -> dict[str, Any]:
    return {"source_url": raw.source_url, "retrieved_at": raw.retrieved_at}

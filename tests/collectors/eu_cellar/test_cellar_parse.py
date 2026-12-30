"""The parser (`document.py`, `formex.py`, `xhtml.py`) on the golden fixtures and edits of them.

The replay (`lawc replay eu_cellar`) compares every field of every fixture; these tests
state the behaviour the expected files encode, so a regenerated expected file cannot
quietly lose it.
"""

import io
import json
import struct
import tracemalloc
import zipfile
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import JsonValue

from lawc.collectors.base import (
    DocRef,
    NormalizedDocument,
    NormalizedProvision,
    ParseError,
    RawSnapshot,
)
from lawc.collectors.eu_cellar import _xml, formex
from lawc.collectors.eu_cellar.document import declared_schema, parse_document
from lawc.collectors.eu_cellar.text import quotation_mark
from lawc.collectors.registry import load_source_package
from lawc.runs.replay import FixtureMeta

FIXTURES = Path(__file__).resolve().parents[3] / "src/lawc/collectors/eu_cellar/fixtures"
SCHEMAS = tuple(load_source_package(FIXTURES.parent).config.schema_versions)
NOTICE = "642e787c-f503-11f1-a9c0-01aa75ed71a1"
GDPR_CONSOLIDATION = "5f2552c2-cc45-11e6-ad7c-01aa75ed71a1"


def snapshot(case: str, body: bytes | None = None, **ref_update: object) -> RawSnapshot:
    meta = FixtureMeta.model_validate_json((FIXTURES / f"{case}.meta.json").read_bytes())
    raw = body if body is not None else next(FIXTURES.glob(f"{case}.raw.*")).read_bytes()
    ref = meta.ref.model_copy(update=ref_update) if ref_update else meta.ref
    return RawSnapshot.from_bytes(
        ref, raw, source_url=meta.source_url, retrieved_at=meta.retrieved_at
    )


def parse(case: str, body: bytes | None = None, **ref_update: object) -> NormalizedDocument:
    return parse_document(snapshot(case, body, **ref_update), schema_versions=SCHEMAS)


def paths(document: NormalizedDocument, prefix: str) -> list[str]:
    return [p.path for p in document.provisions if p.path.startswith(prefix)]


def aliases(document: NormalizedDocument) -> set[tuple[str, str]]:
    return {(alias.scheme, alias.value) for alias in document.work.aliases}


def provision(document: NormalizedDocument, path: str) -> NormalizedProvision:
    return next(p for p in document.provisions if p.path == path)


# --- the GDPR, as published and consolidated ------------------------------------------ #


def test_the_gdpr_as_published_has_its_recitals_and_articles() -> None:
    document = parse("gdpr_en")
    assert document.work.native_id == "3e485e15-11bd-11e6-ba9a-01aa75ed71a1"
    assert document.work.type == "resource_legal"
    assert paths(document, "rct_") == [f"rct_{n}" for n in range(1, 174)]
    assert paths(document, "art_") == [f"art_{n}" for n in range(1, 100)]
    art17 = next(p for p in document.provisions if p.path == "art_17")
    assert art17.number == "17"
    assert art17.heading == "Right to erasure (\u2018right to be forgotten\u2019)"
    assert art17.text.startswith("1. The data subject shall have the right")
    assert all(p.text.strip() for p in document.provisions)


def test_the_gdpr_keys_on_its_cellar_uuid_with_celex_eli_and_oj_aliases() -> None:
    document = parse("gdpr_en")
    assert {
        ("cellar", "3e485e15-11bd-11e6-ba9a-01aa75ed71a1"),
        ("celex", "32016R0679"),
        ("eli", "http://data.europa.eu/eli/reg/2016/679/oj"),
        ("oj", "JOL_2016_119_R_0001"),
    } <= aliases(document)
    expression = document.expression
    assert expression.native_id == "3e485e15-11bd-11e6-ba9a-01aa75ed71a1.en"
    assert expression.language == "en"
    assert expression.valid_from == date(2016, 5, 4)  # OJ L 119 of 4 May 2016
    assert expression.published_on == date(2016, 5, 4)
    assert expression.gazette_ref == "JOL_2016_119_R_0001"
    assert expression.source_declared is False
    assert expression.authoritative is True
    assert expression.authentic_url == "http://data.europa.eu/eli/reg/2016/679/oj/eng/pdf"
    assert (expression.source_format, expression.schema_version) == ("formex", "formex-05")


@pytest.mark.parametrize(
    ("case", "authoritative"),
    [
        ("gdpr_en", True),  # sector 3, published in the OJ
        ("oj_c_notice_en", True),  # an OJ C act
        ("oj_c_notice_nl", True),
        ("oj_c_notice_xhtml", True),  # the format does not change what the act is
        ("gdpr_consolidated_en", False),  # a consolidation has no legal value (F17)
        ("future_consolidation_en", False),
    ],
)
def test_the_official_journal_is_authoritative_and_a_consolidation_is_not(
    case: str, authoritative: bool
) -> None:
    """Blocking 1: docs/api.md §6, the OJ has legal force; consolidations inform."""
    assert parse(case).expression.authoritative is authoritative


def test_metadata_for_all_24_languages_lives_on_the_work() -> None:
    work = parse("gdpr_en").work
    titles = work.metadata["titles"]
    assert isinstance(titles, dict)
    assert len(titles) == 24
    assert str(titles["NLD"]).startswith("Verordening (EU) 2016/679")
    assert len(work.metadata["languages"]) == 24  # type: ignore[arg-type]


def test_footnotes_follow_the_text_of_their_provision() -> None:
    document = parse("gdpr_en")
    noted = [p for p in document.provisions if "\nnote 1: " in p.text]
    assert noted, "the GDPR's footnotes (OJ references in the citations) are kept"


def test_the_gdpr_consolidation_has_no_legal_value_and_names_its_acts() -> None:
    document = parse("gdpr_consolidated_en")
    work, expression = document.work, document.expression
    assert work.type == "act_consolidated"
    assert expression.authoritative is False
    assert expression.valid_from == date(2016, 5, 4)
    assert expression.valid_to is None
    assert expression.source_declared is True
    assert expression.published_on is None
    assert expression.authentic_url == "http://data.europa.eu/eli/reg/2016/679/oj/eng/pdf"
    assert work.metadata["base_act"] == {
        "cellar": "3e485e15-11bd-11e6-ba9a-01aa75ed71a1",
        "celex": "32016R0679",
        "eli": "http://data.europa.eu/eli/reg/2016/679/oj",
    }
    amending = expression.metadata["amending_acts"]
    assert isinstance(amending, list)
    assert amending and "32016R0679" not in amending
    assert str(work.metadata["legal_value"]).startswith("none")
    assert paths(document, "rct_") == []  # a consolidation carries no recitals
    assert paths(document, "art_") == [f"art_{n}" for n in range(1, 100)]


def test_a_consolidation_is_a_dated_version_of_its_base_acts_series() -> None:
    """Blocking 2: one work per base act's consolidations, one expression per version."""
    document = parse("gdpr_consolidated_en")
    work, expression = document.work, document.expression
    assert work.native_id == "consolidated:32016R0679"
    assert expression.native_id == f"{GDPR_CONSOLIDATION}.en"
    # The version's own identifiers name the series (and nothing else does) ...
    assert aliases(document) == {
        ("cellar", GDPR_CONSOLIDATION),
        ("celex", "02016R0679-20160504"),
        ("eli", "http://data.europa.eu/eli/reg/2016/679/2016-05-04"),
        ("consolidation", "2016R0679/20160504"),
    }
    # ... the base act's belong to the act as published, its own work.
    assert ("celex", "32016R0679") not in aliases(document)
    # Which version this is lives on the expression; the work holds what every version shares.
    assert {
        key: expression.metadata[key]
        for key in ("cellar", "celex", "eli", "consolidation_number", "consolidation_date")
    } == {
        "cellar": GDPR_CONSOLIDATION,
        "celex": "02016R0679-20160504",
        "eli": "http://data.europa.eu/eli/reg/2016/679/2016-05-04",
        "consolidation_number": "2016R0679/20160504",
        "consolidation_date": "2016-05-04",
    }
    for key in ("celex", "consolidation_date", "amending_acts", "date_document"):
        assert key not in work.metadata, key


def test_the_series_key_comes_from_the_metadata_not_the_reference() -> None:
    """`parse` is pure: the same hints give the same series whatever the ref's native id."""
    document = parse("gdpr_consolidated_en", native_id="anything")
    assert document.work.native_id == "consolidated:32016R0679"
    assert document.expression.native_id == f"{GDPR_CONSOLIDATION}.en"


@pytest.mark.parametrize("base", [[], ["32016R0679", "32016R0680"]])
def test_a_consolidation_without_exactly_one_base_act_is_refused(base: list[str]) -> None:
    meta = FixtureMeta.model_validate_json(
        (FIXTURES / "gdpr_consolidated_en.meta.json").read_bytes()
    )
    hints = dict(meta.ref.hints)
    recorded = hints["metadata"]
    assert isinstance(recorded, dict)
    hints["metadata"] = {**recorded, "based_on_celex": list[JsonValue](base)}
    with pytest.raises(ParseError, match="base act"):
        parse("gdpr_consolidated_en", hints=hints)


def test_a_reference_without_its_cellar_id_is_refused() -> None:
    meta = FixtureMeta.model_validate_json((FIXTURES / "oj_c_notice_en.meta.json").read_bytes())
    hints = {key: value for key, value in meta.ref.hints.items() if key != "cellar_id"}
    with pytest.raises(ParseError, match="hints"):
        parse("oj_c_notice_en", hints=hints)


def test_a_future_dated_consolidation_is_valid_from_its_date() -> None:
    document = parse("future_consolidation_en")
    assert document.work.native_id == "consolidated:32022D1954"
    assert document.expression.native_id == "2cc3afed-e2c6-11f1-aefc-01aa75ed71a1.en"
    assert document.expression.valid_from == date(2027, 8, 13)
    assert document.expression.valid_to is None
    assert document.expression.schema_version == "formex-06"
    assert ("celex", "02022D1954-20270813") in aliases(document)


# --- an OJ C notice: C/ identifiers, languages and the XHTML fallback ------------------ #


def test_an_oj_c_act_keeps_its_c_identifier_as_an_alias_and_gazette_ref() -> None:
    document = parse("oj_c_notice_en")
    assert document.work.type == "official-journal-act"
    assert {
        ("celex", "52026M12631(01)"),
        ("oj", "C/2026/6591"),
        ("oj", "C_202606591"),
        ("eli", "http://data.europa.eu/eli/C/2026/6591/oj"),
    } <= aliases(document)
    assert document.expression.gazette_ref == "C/2026/6591"
    assert document.expression.published_on == date(2026, 12, 11)
    assert document.expression.valid_from == date(2026, 12, 11)
    assert document.work.metadata["oj_collection"] == "OJ-C"
    [body] = document.provisions
    assert body.path == "txt"
    assert "On 8 December 2026, the Commission decided" in body.text
    assert (
        "\nnote 1: OJ L 24, 29.1.2004, p. 1, ELI: http://data.europa.eu/eli/reg/2004/139/oj."
        in (body.text)
    )
    assert "\u2018Competition policy\u2019" in body.text  # QUOT.START and QUOT.END restored


def test_each_language_is_its_own_expression_of_the_same_work() -> None:
    english, dutch = parse("oj_c_notice_en"), parse("oj_c_notice_nl")
    assert english.work == dutch.work
    assert dutch.expression.native_id == f"{NOTICE}.nl"
    assert dutch.expression.language == "nl"
    assert str(dutch.expression.title).startswith("Besluit om geen bezwaar aan te tekenen")
    assert [p.path for p in dutch.provisions] == [p.path for p in english.provisions]


def test_the_xhtml_fallback_gives_the_same_paths_without_the_page_furniture() -> None:
    document = parse("oj_c_notice_xhtml")
    assert (document.expression.source_format, document.expression.schema_version) == (
        "xhtml",
        "xhtml",
    )
    [body] = document.provisions
    assert body.path == "txt"
    assert "On 8 December 2026, the Commission decided" in body.text
    assert "Official Journal" not in body.text
    assert "C series" not in body.text


def test_a_file_in_another_language_than_the_reference_is_refused() -> None:
    with pytest.raises(ParseError, match="language"):
        parse("oj_c_notice_nl", language="en", expression_native_id=f"{NOTICE}.en")


def test_a_reference_without_its_metadata_is_refused() -> None:
    with pytest.raises(ParseError, match="hints"):
        parse("oj_c_notice_en", hints={})


# --- the older Formex schemas: formex-01 (2004) to formex-04 (2007 to 2009) ------------- #


def test_source_toml_declares_every_formex_family_cellar_served() -> None:
    """W27 added formex-02 and formex-03; W47 formex-01 and formex-04, which the backfill
    of 2026-12-21 refused 6,582 times. All read like formex-05."""
    assert (*(f"formex-0{n}" for n in range(1, 7)), "xhtml") == SCHEMAS


def test_a_formex_01_regulation_reads_its_articles_notes_and_annex_table() -> None:
    document = parse("formex01_regulation_en")
    assert document.expression.schema_version == "formex-01"
    assert document.expression.metadata["schema_file"] == "formex-01.01-20040501"
    assert document.expression.valid_from == date(2004, 12, 2)  # OJ L 357 of 2.12.2004
    assert [p.path for p in document.provisions] == [
        "txt",
        *(f"rct_{n}" for n in range(1, 8)),
        "art_1",
        "anx_1",
    ]
    assert provision(document, "rct_1").text.endswith("\nnote 1: OJ L 196, 28.7.1999, p. 3.")
    annex = provision(document, "anx_1")
    assert annex.heading == "ANNEX"
    assert annex.text.splitlines() == [
        "QUANTITATIVE LIMITS",
        "(tonnes)",
        "Products | 2004",
        "SA (flat products)",
        "SA1 (coils) | 55228",
        "SA1a (coils for re-rolling) | 5500",
        "SA2 (heavy plate) | 852",
        "SA3 (other flat products) | 80082",
    ]


def test_a_formex_04_decision_reads_its_articles_and_annex_table() -> None:
    document = parse("formex04_decision_en")
    assert document.expression.schema_version == "formex-04"
    assert document.expression.metadata["schema_file"] == "formex-04.00-20061031"
    assert document.expression.valid_from == date(2008, 4, 26)  # OJ L 114 of 26.4.2008
    assert [p.path for p in document.provisions] == [
        "txt",
        *(f"rct_{n}" for n in range(1, 6)),
        "art_1",
        "art_2",
        "anx_1",
    ]
    assert provision(document, "art_2").text == "This Decision is addressed to the Member States."
    assert provision(document, "anx_1").text.splitlines()[-1] == (
        "10. | BG 2612047 | \u2018Balgarsko sirene\u2019 OOD | "
        "gr. Haskovo bul. \u2018Saedinenie\u2019 94"
    )


def test_an_xhtml_decision_keeps_the_agreement_and_the_annex_attached_to_it() -> None:
    """A recorded page of three `eli-container`s (W47): the reader once kept the first."""
    document = parse("xhtml_decision_with_agreement_en")
    assert [p.path for p in document.provisions] == [
        "txt",
        *(f"rct_{n}" for n in range(1, 6)),
        *(f"art_{n}" for n in range(1, 5)),
        "doc_1",
        "anx_1",
    ]
    agreement = provision(document, "doc_1")
    assert agreement.heading is not None
    assert agreement.heading.startswith("AGREEMENT between the European Community and the Kin")
    assert "THE KINGDOM OF NORWAY (hereinafter referred to as Norway)" in agreement.text
    assert provision(document, "anx_1").heading == "ANNEX"
    assert provision(document, "anx_1").text.startswith("Norway's financial contribution\n1. |")


def test_a_formex_02_directive_reads_like_a_formex_05_act() -> None:
    document = parse("formex02_directive_en")
    expression = document.expression
    assert (expression.source_format, expression.schema_version) == ("formex", "formex-02")
    assert expression.metadata["schema_file"] == "formex-02.00-20050101"
    assert expression.title is not None
    assert expression.title.startswith("Commission Directive 2005/28/EC of 8 April 2005 laying")
    assert expression.valid_from == date(2005, 4, 9)  # OJ L 91 of 9 April 2005
    assert expression.published_on == date(2005, 4, 9)
    assert document.work.type == "resource_legal"
    assert ("celex", "32005L0028") in aliases(document)
    assert paths(document, "rct_") == [f"rct_{n}" for n in range(1, 13)]
    assert paths(document, "art_") == [f"art_{n}" for n in range(1, 34)]
    article = provision(document, "art_10")
    assert (article.number, article.heading) == ("10", None)  # the act has no subtitles
    assert article.text.splitlines()[:2] == [
        "1. In order to obtain the authorisation the applicant must meet at least the "
        "following requirements:",
        "(a) specify in his application the types of medicinal products and pharmaceutical "
        "forms to be manufactured or imported;",
    ]
    text = provision(document, "txt").text
    assert "CHAPTER 7\nFINAL PROVISIONS" in text  # chapter titles are text, as in the GDPR
    assert "Done at Brussels, 8 April 2005." in text
    assert "\nnote 1: OJ L 121, 1.5.2001, p. 34." in text


def test_a_formex_03_regulation_keeps_its_annex_file_and_quotation_marks() -> None:
    document = parse("formex03_regulation_en")
    assert document.expression.schema_version == "formex-03"
    assert document.expression.metadata["schema_file"] == "formex-03.00-20051001"
    assert document.expression.valid_from == date(2006, 12, 22)  # OJ L 367 of 22.12.2006
    assert [p.path for p in document.provisions] == [
        "txt",
        *(f"rct_{n}" for n in range(1, 12)),
        *(f"art_{n}" for n in range(1, 7)),
        "anx_1",
    ]
    assert "hereinafter \u2018essential substances\u2019," in provision(document, "rct_5").text
    annex = provision(document, "anx_1")  # the descriptor's DOC.SUB.PUB file
    assert annex.heading == "ANNEX"
    lines = annex.text.splitlines()
    assert lines[:3] == [
        "List of substances essential for the treatment of equidae",
        "The withdrawal period for each of the substances on the following list shall be "
        "six months.",
        "Indication | Active substance | Justification and explanation of use",
    ]
    # TI.BLK, a block title inside the table, is a line of its own.
    assert (
        lines[3] == "Anaesthetics, analgesics and substances used in association with anaesthesia"
    )


# --- Formex edge cases, on edited files ------------------------------------------------ #


def _zip(files: dict[str, str | bytes], compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=compression) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


SCHEMA = (
    'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
    'xsi:noNamespaceSchemaLocation="http://formex.publications.europa.eu/schema/'
    'formex-06.02.3-20250123.xd"'
)


def _act(
    body: str,
    schema: str = SCHEMA,
    extra: dict[str, str | bytes] | None = None,
    compression: int = zipfile.ZIP_DEFLATED,
) -> bytes:
    files: dict[str, str | bytes] = {
        "X.doc.fmx.xml": f'<DOC {schema}><FMX><DOC.MAIN.PUB><REF.PHYS FILE="X.xml"/>'
        "</DOC.MAIN.PUB></FMX></DOC>",
        "X.xml": f"<ACT {schema}><BIB.INSTANCE><LG.DOC>EN</LG.DOC></BIB.INSTANCE>"
        f"<ENACTING.TERMS>{body}</ENACTING.TERMS></ACT>",
    }
    return _zip(files | (extra or {}), compression)


def test_articles_quoted_in_an_amendment_stay_text_of_the_amending_article() -> None:
    body = (
        '<ARTICLE IDENTIFIER="001"><TI.ART>Article 1</TI.ART><ALINEA>Article 5 is replaced:'
        '<QUOT.S><ARTICLE IDENTIFIER="005"><TI.ART>Article 5</TI.ART><ALINEA>New text.'
        "</ALINEA></ARTICLE></QUOT.S></ALINEA></ARTICLE>"
        '<ARTICLE IDENTIFIER="002"><TI.ART>Article 2</TI.ART><ALINEA>In force.</ALINEA></ARTICLE>'
    )
    document = parse("oj_c_notice_en", _act(body))
    assert [p.path for p in document.provisions] == ["art_1", "art_2"]
    assert "New text." in document.provisions[0].text


def test_a_broken_quotation_mark_code_gives_a_plain_mark() -> None:
    """One EU file has `CODE="00"` where a closing mark belongs. Postgres cannot store the
    character it names, and that ended a run of days (run 44)."""
    body = (
        '<ARTICLE IDENTIFIER="001"><ALINEA>Диплома <QUOT.START CODE="00AB"/>Магистър'
        '<QUOT.END CODE="00"/> по фармация</ALINEA></ARTICLE>'
    )
    document = parse("oj_c_notice_en", _act(body))
    assert document.provisions[0].text == 'Диплома «Магистър" по фармация'


@pytest.mark.parametrize(
    ("code", "mark"),
    [
        *(
            (code, chr(int(code, 16)))
            for code in [
                "0022",
                "0027",
                "00AB",
                "00BB",
                "2018",
                "2019",
                "201A",
                "201C",
                "201D",
                "201E",
                "2039",
                "203A",
                "00A0",
            ]
        ),
        *((code, '"') for code in (None, "", "00", "0000", "1F", "D800", "DFFF", "FFFF")),
        *((code, '"') for code in ("110000", "FFFFFFFFFFFF", "-1", "quot")),
    ],
)
def test_a_quotation_mark_code_names_a_character_xml_allows(code: str | None, mark: str) -> None:
    assert quotation_mark(code) == mark


def test_a_repeated_article_number_gets_a_unique_path() -> None:
    body = (
        '<ARTICLE IDENTIFIER="004a"><ALINEA>One.</ALINEA></ARTICLE>'
        '<ARTICLE IDENTIFIER="004a"><ALINEA>Two.</ALINEA></ARTICLE>'
    )
    document = parse("oj_c_notice_en", _act(body))
    assert [p.path for p in document.provisions] == ["art_4a", "art_4a@2"]


def test_a_table_row_joins_its_cells_and_leaves_empty_ones_out() -> None:
    body = (
        '<ARTICLE IDENTIFIER="001"><ALINEA><TBL><CORPUS><ROW><CELL>a</CELL><CELL><IE/></CELL>'
        "<CELL>b</CELL></ROW></CORPUS></TBL></ALINEA></ARTICLE>"
    )
    document = parse("oj_c_notice_en", _act(body))
    assert document.provisions[0].text == "a | b"


def test_an_unknown_formex_family_is_refused_and_declared() -> None:
    schema = SCHEMA.replace("formex-06.02.3", "formex-07.00.0")
    body = _act('<ARTICLE IDENTIFIER="001"><ALINEA>x</ALINEA></ARTICLE>', schema)
    raw = snapshot("oj_c_notice_en", body)
    assert declared_schema(raw.body) == "formex-07"
    with pytest.raises(ParseError, match="formex-07"):
        parse_document(raw, schema_versions=SCHEMAS)


def test_a_file_without_text_is_refused() -> None:
    with pytest.raises(ParseError, match="no text"):
        parse("oj_c_notice_en", _act(""))


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (_zip({"X.doc.fmx.xml": "<DOC/>"}), "no Formex document"),
        (_act('<!ENTITY a "b">'), "ENTITY"),
        (b"PK\x03\x04 not really a zip", "ZIP"),
        (b"%PDF-1.7", "neither a Formex ZIP nor XHTML"),
    ],
)
def test_broken_or_hostile_files_are_refused(body: bytes, message: str) -> None:
    with pytest.raises(ParseError, match=message):
        parse("oj_c_notice_en", body)


# --- the ZIP's bounds: a hostile or broken archive fails cleanly ------------------------ #

ARTICLE = '<ARTICLE IDENTIFIER="001"><ALINEA>In force.</ALINEA></ARTICLE>'
TIFF = b"II*\x00" + bytes(range(256)) * 8  # 2 KiB, like CELLAR's glyph images


def _images(count: int) -> dict[str, str | bytes]:
    """`count` TIFF members, as a consolidation carries for its formulas and glyphs."""
    return {f"L_202501094EN.{n:06d}.fmx.tif": TIFF for n in range(count)}


def test_a_consolidation_with_389_files_parses() -> None:
    """W27: 32012R0036 and 32013D0255 come as 2 XML files and 387 TIFF images (1.3 MB)."""
    body = _act(
        ARTICLE + '<INCL.ELEMENT FILEREF="L_202501094EN.000001.fmx.tif"/>', extra=_images(387)
    )
    assert len(zipfile.ZipFile(io.BytesIO(body)).namelist()) == 389
    document = parse("oj_c_notice_en", body)
    assert [(p.path, p.text) for p in document.provisions] == [("art_1", "In force.")]


def test_the_member_count_is_bounded_far_above_real_acts() -> None:
    limit = formex.MAX_MEMBERS
    assert limit >= 2000  # five times the 389 of the largest act seen
    assert parse("oj_c_notice_en", _act(ARTICLE, extra=_images(limit - 2))).provisions
    with pytest.raises(ParseError, match=f"{limit + 1} members, more than {limit}"):
        parse("oj_c_notice_en", _act(ARTICLE, extra=_images(limit - 1)))


def test_an_xml_member_over_the_size_bound_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """An XML member (W47): W36's version of this test used an image, which no longer counts."""
    filler = bytes(2000)
    monkeypatch.setattr(formex, "MAX_MEMBER_SIZE", len(filler))
    assert parse("oj_c_notice_en", _act(ARTICLE, extra={"a.toc.xml": filler})).provisions
    body = _act(ARTICLE, extra={"a.toc.xml": filler + b"!"})
    with pytest.raises(
        ParseError, match=rf"a\.toc\.xml unpacks to {len(filler) + 1} bytes, more than"
    ):
        parse("oj_c_notice_en", body)
    assert declared_schema(body) is None  # refused, not guessed


def test_a_zip_whose_xml_is_over_the_total_bound_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The XML members alone make the total; the images next to them do not count (W47)."""
    body = _act(ARTICLE, extra=_images(3))
    members = zipfile.ZipFile(io.BytesIO(body)).infolist()
    total = sum(info.file_size for info in members if info.filename.endswith(".xml"))
    monkeypatch.setattr(formex, "MAX_UNCOMPRESSED", total)
    assert parse("oj_c_notice_en", body).provisions
    monkeypatch.setattr(formex, "MAX_UNCOMPRESSED", total - 1)
    match = f"unpacks to {total} bytes of XML in all, more than {total - 1}"
    with pytest.raises(ParseError, match=match):
        parse("oj_c_notice_en", body)


def test_an_xml_member_that_expands_like_a_zip_bomb_is_refused() -> None:
    """2 MiB of zeros deflates to about 2 KiB, a ratio near 1,000; Formex XML is under 10.
    The ratio applies to the members the parser reads: the XML files (W36)."""
    bomb = bytes(2 * 1024 * 1024)
    body = _act(ARTICLE, extra={"filler.xml": bomb})
    with pytest.raises(ParseError, match=r"filler\.xml expands"):
        parse("oj_c_notice_en", body)
    info = zipfile.ZipFile(io.BytesIO(body)).getinfo("filler.xml")
    assert info.file_size / info.compress_size > formex.MAX_RATIO
    # The ratio applies above MIN_RATIO_SIZE: a small, very compressible member is harmless.
    small = bytes(formex.MIN_RATIO_SIZE)
    assert parse("oj_c_notice_en", _act(ARTICLE, extra={"small.toc.xml": small})).provisions


def test_an_image_over_the_ratio_no_longer_refuses_the_act() -> None:
    """W36: run 7 had 415 parse failures; the 50 its stats keep were .fmx.tif images that
    expand 101-202 times. The parser never reads an image, so its ratio is not checked
    and it is never decompressed."""
    image = b"II*\x00" + bytes(2 * 1024 * 1024)
    name = "L_202501094EN.000001.fmx.tif"
    body = _act(ARTICLE + f'<INCL.ELEMENT FILEREF="{name}"/>', extra={name: image})
    info = zipfile.ZipFile(io.BytesIO(body)).getinfo(name)
    assert info.file_size > formex.MIN_RATIO_SIZE
    assert info.file_size / info.compress_size > formex.MAX_RATIO
    document = parse("oj_c_notice_en", body)
    assert [(p.path, p.text) for p in document.provisions] == [("art_1", "In force.")]


def test_images_do_not_count_against_the_size_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    """W36 kept images inside the size bounds; W47 took them out. No image is ever
    unpacked, and the rule refused 47 files of 12 acts whose XML was at most 2 MB."""
    image = bytes(2 * 1024 * 1024)
    body = _act(ARTICLE, extra={"a.fmx.tif": image, "b.fmx.tif": image})
    monkeypatch.setattr(formex, "MAX_MEMBER_SIZE", len(image) - 1)  # each image is over it
    monkeypatch.setattr(formex, "MAX_UNCOMPRESSED", len(image))  # and so are both together
    document = parse("oj_c_notice_en", body)
    assert [(p.path, p.text) for p in document.provisions] == [("art_1", "In force.")]
    with pytest.raises(ParseError, match=r"a\.fmx\.tif is not an XML member"):
        formex.FormexZip(body).read("a.fmx.tif")


def test_the_element_bound_covers_all_the_files_of_a_zip(monkeypatch: pytest.MonkeyPatch) -> None:
    """The act's tree is still held while each annex is read, so the bound is on the ZIP:
    files each under it can be over it together."""
    row = "<P>1</P>" * 30
    descriptor = (
        f'<DOC {SCHEMA}><FMX><DOC.MAIN.PUB><REF.PHYS FILE="X.xml"/></DOC.MAIN.PUB>'
        '<DOC.SUB.PUB><REF.PHYS FILE="Y.xml"/></DOC.SUB.PUB></FMX></DOC>'
    )
    annex = f"<ANNEX><CONTENTS>{row}</CONTENTS></ANNEX>"
    body = _act(ARTICLE + row, extra={"X.doc.fmx.xml": descriptor, "Y.xml": annex})
    assert [p.path for p in parse("oj_c_notice_en", body).provisions] == ["art_1", "txt", "anx_1"]
    monkeypatch.setattr(_xml, "MAX_ELEMENTS", 60)  # each file holds under 45
    with pytest.raises(ParseError, match=r"the Formex ZIP holds about \d+ elements, more than 60"):
        parse("oj_c_notice_en", body)


def test_a_member_the_parser_does_not_read_is_never_decompressed() -> None:
    """Skipping the ratio check is safe only while nothing reads those members."""
    archive = formex.FormexZip(_act(ARTICLE, extra={"a.fmx.tif": TIFF}))
    with pytest.raises(ParseError, match=r"a\.fmx\.tif is not an XML member"):
        archive.read("a.fmx.tif")
    assert archive.read("X.xml").startswith(b"<ACT")


def test_a_corrupt_member_is_a_parse_error_not_a_crash() -> None:
    """A member whose bytes do not match its CRC (a broken or edited archive)."""
    body = _act(ARTICLE, compression=zipfile.ZIP_STORED)
    broken = body.replace(b"In force.", b"In forcE.")
    assert broken != body
    with pytest.raises(ParseError, match=r"X\.xml cannot be read"):
        parse("oj_c_notice_en", broken)
    assert declared_schema(broken) is None


def _lie(body: bytes, name: str, size: int) -> bytes:
    """`body` with member `name` declaring `size` unpacked bytes, in its local header and
    its central-directory entry alike (offsets from the ZIP specification, APPNOTE 4.3)."""
    data = bytearray(body)
    local = zipfile.ZipFile(io.BytesIO(body)).getinfo(name).header_offset
    assert data[local : local + 4] == b"PK\x03\x04"
    struct.pack_into("<I", data, local + 22, size)
    start = data.find(b"PK\x01\x02")
    while start != -1:
        (length,) = struct.unpack_from("<H", data, start + 28)
        if data[start + 46 : start + 46 + length] == name.encode():
            struct.pack_into("<I", data, start + 24, size)
            return bytes(data)
        start = data.find(b"PK\x01\x02", start + 4)
    raise AssertionError(name)


def test_a_member_that_lies_about_its_size_is_refused_without_inflating_it() -> None:
    """A main file that declares 1,000 bytes but inflates to 32 MiB passes every header
    check. zipfile's `read()` inflates up to 1 GiB before it truncates to the declared
    size, so the parser reads in chunks: the peak stays far below what the member holds."""
    inflated = 32 * 1024 * 1024
    body = _lie(_act(ARTICLE + " " * inflated), "X.xml", 1000)
    assert len(body) < inflated // 100
    assert zipfile.ZipFile(io.BytesIO(body)).getinfo("X.xml").file_size == 1000
    tracemalloc.start()
    try:
        with pytest.raises(ParseError, match=r"member X\.xml cannot be read"):
            parse("oj_c_notice_en", body)
        assert declared_schema(body) is None
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 4 * 1024 * 1024, f"peak {peak} bytes"


def test_a_member_neither_stored_nor_deflated_is_refused() -> None:
    """CELLAR stores or deflates; another method is a decoder the bounds were not set for."""
    buffer = io.BytesIO(_act(ARTICLE))
    with zipfile.ZipFile(buffer, "a") as archive:
        archive.writestr("figure.tif", TIFF, compress_type=zipfile.ZIP_BZIP2)
    body = buffer.getvalue()
    with pytest.raises(ParseError, match=r"member figure\.tif is compressed with method 12"):
        parse("oj_c_notice_en", body)
    assert declared_schema(body) is None


def test_reading_counts_what_each_member_and_all_members_unpack(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Behind the header checks, the bytes read are counted: per member up to its declared
    size and MAX_MEMBER_SIZE, across members up to MAX_UNCOMPRESSED."""
    body = _act(ARTICLE)
    sizes = {i.filename: i.file_size for i in zipfile.ZipFile(io.BytesIO(body)).infolist()}
    archive = formex.FormexZip(body)  # opened within the bounds as they are
    assert archive.read("X.xml").startswith(b"<ACT")
    archive = formex.FormexZip(body)
    monkeypatch.setattr(formex, "MAX_MEMBER_SIZE", 10)  # lowered after the header checks
    with pytest.raises(ParseError, match=r"member X\.xml unpacks to more than 10 bytes"):
        archive.read("X.xml")
    monkeypatch.undo()
    limit = sizes["X.doc.fmx.xml"] + 10
    archive = formex.FormexZip(body)
    monkeypatch.setattr(formex, "MAX_UNCOMPRESSED", limit)
    assert archive.read("X.doc.fmx.xml")
    with pytest.raises(ParseError, match=f"unpacks to more than {limit} bytes in all"):
        archive.read("X.xml")


def test_declared_schema_reads_the_main_document_of_each_fixture() -> None:
    expected = {
        "gdpr_en": "formex-05",
        "gdpr_consolidated_en": "formex-05",
        "future_consolidation_en": "formex-06",
        "oj_c_notice_en": "formex-06",
        "oj_c_notice_xhtml": "xhtml",
        "xhtml_decision_with_agreement_en": "xhtml",
        "formex01_regulation_en": "formex-01",
        "formex02_directive_en": "formex-02",
        "formex03_regulation_en": "formex-03",
        "formex04_decision_en": "formex-04",
        "feed_page": None,
    }
    for case, family in expected.items():
        assert declared_schema(snapshot(case).body) == family, case


def test_pin_the_fixture_references_point_at_cellar_content_negotiation() -> None:
    for meta_path in FIXTURES.glob("*.meta.json"):
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        ref = DocRef.model_validate(meta["ref"])
        assert ref.url is not None
        assert ref.url.startswith("https://publications.europa.eu/resource/cellar/")
        assert "eur-lex" not in meta["source_url"]
        assert datetime.fromisoformat(meta["retrieved_at"]).tzinfo == UTC


# --- what the answer left out (W78) ---------------------------------------------------- #

ALWAYS = ("work.metadata.titles", "work.metadata.languages")
"""How many titles a law has is not known, so its titles are always joined."""


def unstated(case: str, *without: str) -> set[str]:
    """The fields that the reader calls unstated when the metadata lacks the keys `without`."""
    hints = dict(snapshot(case).ref.hints)
    metadata = hints["metadata"]
    assert isinstance(metadata, dict)
    hints["metadata"] = {key: value for key, value in metadata.items() if key not in without}
    document = parse(case, hints=hints)
    assert set(ALWAYS) <= set(document.unstated)
    return set(document.unstated) - set(ALWAYS)


@pytest.mark.parametrize(
    ("without", "fields"),
    [
        ("celex", {"work.metadata.celex"}),
        ("sector", {"work.metadata.sector"}),
        ("title", {"expression.title"}),
        ("date_document", {"work.metadata.date_document"}),
        ("date_entry_into_force", {"work.metadata.dates_entry_into_force"}),
        ("date_end_of_validity", {"expression.valid_to"}),
        ("eli", {"expression.authentic_url"}),
    ],
)
def test_an_act_names_what_its_answer_left_out(without: str, fields: set[str]) -> None:
    assert unstated("gdpr_en", without) == unstated("gdpr_en") | fields
    assert not fields & unstated("gdpr_en")


DATES = {"expression.published_on", "expression.valid_from"}


def test_the_dates_of_an_act_that_can_have_two_issues_are_always_named() -> None:
    """778 older acts have more than one issue date. One date does not say that it is the first."""
    assert unstated("gdpr_en") >= DATES
    assert unstated("gdpr_en", "issue_date") >= DATES


def test_an_oj_act_names_its_dates_only_without_its_publication_date() -> None:
    assert not DATES & unstated("oj_c_notice_en")
    assert unstated("oj_c_notice_en", "date_publication") >= DATES


def test_an_issue_date_is_no_publication_date_of_an_oj_act() -> None:
    hints: Any = json.loads(json.dumps(snapshot("oj_c_notice_en").ref.hints))
    del hints["metadata"]["date_publication"]
    hints["metadata"]["issue_date"] = ["2026-12-09"]
    expression = parse("oj_c_notice_en", hints=hints).expression
    assert (expression.published_on, expression.valid_from) == (None, date(2026, 12, 9))


def test_an_xhtml_file_is_named_as_a_second_choice() -> None:
    of_the_file = {f"expression.metadata.{k}" for k in ("format", "schema_file")}
    assert unstated("oj_c_notice_xhtml") >= {"expression.text", *of_the_file}
    assert "expression.text" not in unstated("oj_c_notice_en")


def test_a_reference_from_the_identifiers_is_only_a_second_choice() -> None:
    assert "expression.gazette_ref" in unstated("oj_c_notice_en", "oj_reference")
    assert "expression.gazette_ref" not in unstated("oj_c_notice_en")


def test_an_open_end_that_is_written_out_is_stated() -> None:
    """9999-12-31: the act has no end. Without the key, the end is unknown."""
    document = parse("gdpr_en")
    assert document.expression.valid_to is None
    assert "expression.valid_to" not in document.unstated


def test_an_oj_act_names_its_reference_and_series() -> None:
    case, names = "oj_c_notice_en", {"expression.gazette_ref", "work.metadata.oj_collection"}
    assert names <= unstated(case, "oj_reference", "id_document", "oj_collection")
    assert not names & unstated(case)


def test_a_consolidation_names_its_own_fields() -> None:
    case = "gdpr_consolidated_en"
    assert unstated(case) == set()
    keys = (
        "celex",
        "eli",
        "id_document",
        "date_consolidated",
        "based_on_eli",
        "consolidates_celex",
    )
    assert unstated(case, *keys) == {
        "expression.metadata.celex",
        "expression.metadata.eli",
        "expression.metadata.consolidation_number",
        "expression.metadata.consolidation_date",
        "expression.metadata.amending_acts",
        "expression.authentic_url",
        "expression.valid_from",
        "expression.source_declared",
        "work.metadata.base_act",
    }

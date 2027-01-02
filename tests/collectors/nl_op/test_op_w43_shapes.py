"""The last unread shapes of backfill windows 2 to 4 (W43).

Four files kept runs 21, 22 and 25 quarantined as drift (docs/sources/nl-op.md §5):

- A, taught: the pre-2009 SDU markup, a Staatscourant article (`<stcart>`, run 21) and a
  Staatsblad issue (`<staatsbl>`, run 25), named `op-sdu/stcart/1.5` and
  `op-sdu/staatsbl/axml_1.8` by their root and DTD version,
  and read through `sdu.py` with the parser's own builder (the article's fixture is
  invented);
- C, taught: a Staatscourant `officiele-publicatie` that declares nothing and is no
  insolvency list (run 22), named `op-undeclared/officiele-publicatie`;
- B, named and refused: a ministry's editing-tool export (`<tan:document>`, run 25), named
  `op-refused/tangelo-document` and listed under `refused_schema_versions`, so it is a
  parse failure, not drift.

The rules stay narrow: any other root, a body that is not XML, a file that is partly an
insolvency list, an undeclared file of another collection, and a file with another DOCTYPE
or an ENTITY are still `<none>`, drift.

A gazette publication is authoritative only from 1 July 2009, by its publication date (the
owner's decision, 2026-12-24).
"""

from datetime import date

import pytest
from pydantic import JsonValue

from lawc.collectors.base import NormalizedDocument, ParseError, RawSnapshot
from lawc.collectors.nl_bwb._xml import read_xml
from lawc.collectors.nl_op import sdu
from lawc.collectors.nl_op.publication import (
    INSOLVENCY_LIST,
    INSOLVENCY_RUBRIEK,
    TANGELO_REFUSED,
    TANGELO_SCHEMA,
    UNDECLARED,
    UNDECLARED_PUBLICATION,
    parse_publication,
    schema_from_location,
)
from lawc.collectors.registry import RegisteredSource
from lawc.runs.replay import fixtures_of
from lawc.runs.service import _Tally

STCART = "op-sdu/stcart/1.5"
STAATSBL = "op-sdu/staatsbl/axml_1.8"
_XSI = b'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'
_UNKNOWN_XSD = b"https://example.org/op-xsd-2099-01-01/op-xsd-2099-01-01.xsd"
CASES = {
    "stcrt_sdu_article": STCART,
    "stb_sdu_besluit": STAATSBL,
    "stcrt_undeclared_aanwijzing": UNDECLARED_PUBLICATION,
}
REFUSED_CASE = "kst_tangelo_export"
TANGELO_ROOT = b'<tan:document xmlns:tan="http://www.tangelo.nl" locale="nl-NL">'


def golden(nl_op: RegisteredSource, case: str) -> RawSnapshot:
    [fixture] = [f for f in fixtures_of(nl_op) if f.name == case]
    return fixture.raw_snapshot()


def rehint(raw: RawSnapshot, *, body: bytes | None = None, **hints: JsonValue) -> RawSnapshot:
    """`raw` with another body and some of its reference's hints replaced."""
    ref = raw.ref.model_copy(update={"hints": {**raw.ref.hints, **hints}})
    return RawSnapshot.from_bytes(
        ref,
        raw.body if body is None else body,
        source_url=raw.source_url,
        retrieved_at=raw.retrieved_at,
    )


def parse_raw(nl_op: RegisteredSource, raw: RawSnapshot) -> NormalizedDocument:
    return parse_publication(raw, schema_versions=nl_op.config.schema_versions)


def sniff(nl_op: RegisteredSource, raw: RawSnapshot) -> str | None:
    """What the run tallies for `raw` (`declared_schema_version`)."""
    return nl_op.create().declared_schema_version(raw)


def lines(document: NormalizedDocument, path: str) -> list[str]:
    [provision] = [p for p in document.provisions if p.path == path]
    return provision.text.split("\n")


# --- every new shape has a name the run knows ---------------------------------------------- #


@pytest.mark.parametrize(("case", "name"), CASES.items())
def test_each_taught_shape_is_named_declared_and_parsed(
    nl_op: RegisteredSource, case: str, name: str
) -> None:
    raw = golden(nl_op, case)
    assert sniff(nl_op, raw) == name
    assert name in nl_op.config.schema_versions
    document = parse_raw(nl_op, raw)
    assert document.expression.schema_version == name
    assert document.expression.source_format == "op-xml"
    assert all(p.text.strip() for p in document.provisions)


def test_the_editing_tool_export_is_named_refused_and_not_read(nl_op: RegisteredSource) -> None:
    raw = golden(nl_op, REFUSED_CASE)
    assert sniff(nl_op, raw) == TANGELO_SCHEMA
    assert TANGELO_SCHEMA in nl_op.config.refused_schema_versions
    assert TANGELO_SCHEMA not in nl_op.config.schema_versions
    with pytest.raises(ParseError, match=TANGELO_REFUSED):
        parse_raw(nl_op, raw)


def test_the_run_counts_the_four_files_and_none_is_drift(nl_op: RegisteredSource) -> None:
    tally = _Tally(source=nl_op, run_id=0, sink=None)
    for case in (*CASES, REFUSED_CASE):
        tally.note_version(sniff(nl_op, golden(nl_op, case)))
    assert tally.drift() == {}
    assert tally.schema_versions[TANGELO_SCHEMA] == 1
    assert sum(tally.schema_versions.values()) == 4


# --- A: the pre-2009 SDU markup ------------------------------------------------------------ #


def test_a_staatscourant_article_has_its_articles_between_its_blocks(
    nl_op: RegisteredSource,
) -> None:
    """The invented article: the issuer and title from the front matter, `al` and `tuskop`
    as lines, `art` with `lid` as units, and the signature; the issue data and the
    `witreg` blank lines give no line."""
    raw = golden(nl_op, "stcrt_sdu_article")
    document = parse_raw(nl_op, raw)
    assert document.work.type == "staatscourant"
    assert document.expression.authoritative is False  # published in 2008
    assert [(p.path, p.number) for p in document.provisions] == [
        ("tekst-1", None),
        ("artikel-1", "1"),
        ("artikel-2", "2"),
        ("tekst-2", None),
    ]
    assert lines(document, "tekst-1") == [
        "Gemeente Voorbeeldstad",
        "Verordening op het gebruik van de gemeentelijke fietsenstalling",
        "De raad van de gemeente Voorbeeldstad;",
        "gelet op het voorstel van burgemeester en wethouders;",
        "Besluit:",  # a tuskop: a heading line
        "vast te stellen de volgende verordening.",
    ]
    assert lines(document, "artikel-2") == [
        "1. De stalling is dagelijks open van 6.00 uur tot 24.00 uur.",
        "2. Een fiets die langer dan 28 dagen in de stalling staat, mag worden verwijderd.",
    ]
    assert lines(document, "tekst-2") == [
        "Slotbepaling",
        "Deze verordening treedt in werking op 1 juli 2008.",
        "Voorbeeldstad,",
        "20 mei 2008",
        "A. Voorbeeld",
    ]
    root = read_xml(raw.body, "fixture")
    assert len(root.findall("body/witreg")) == 3
    text = "\n".join(p.text for p in document.provisions)
    assert "Uit: Staatscourant" not in text
    assert "099-0101" not in text
    assert "\n\n" not in text


def test_a_staatsblad_issue_has_its_articles_between_preamble_and_closing(
    nl_op: RegisteredSource,
) -> None:
    """stb-2006-390, trimmed: the intitule and aanhef, five articles (`art` and `wart`),
    then one block with the closing, the signature, the issue line and the annex."""
    document = parse_raw(nl_op, golden(nl_op, "stb_sdu_besluit"))
    assert document.work.type == "staatsblad"
    assert document.expression.authoritative is False  # published in 2006
    assert [(p.path, p.number) for p in document.provisions] == [
        ("tekst-1", None),
        ("artikel-2", "2"),
        ("artikel-12", "12"),
        ("artikel-14", "14"),
        ("artikel-15", "15"),
        ("artikel-19", "19"),
        ("tekst-2", None),
    ]
    preamble = lines(document, "tekst-1")
    assert preamble[0].startswith("Besluit van 13 juli 2006, houdende regels")  # soort inline
    assert preamble[3].startswith("Gelet op richtlijn nr. 91/689/EEG van de Raad")  # grslag
    assert preamble[3].endswith("artikelen 8.40, 8.41, 8.42 en 21.8 van de Wet milieubeheer,")
    assert preamble[-1] == "Hebben goedgevonden en verstaan:"
    assert not any(word in line for line in preamble for word in ("Jaargang", "STB10368"))
    assert lines(document, "artikel-2")[0] == "1. Dit besluit is van toepassing op:"  # lid nr
    assert lines(document, "artikel-2")[-1].startswith("2. Dit besluit is eveneens")
    assert lines(document, "artikel-14")[1].startswith("1. Artikel 1, eerste lid")  # wond
    assert lines(document, "artikel-15")[1].startswith("n. de inrichting")  # arttkst
    closing = lines(document, "tekst-2")
    assert closing[3:13] == [
        "'s-Gravenhage,",
        "13 juli 2006",
        "Beatrix",
        "De Staatssecretaris van Volkshuisvesting, Ruimtelijke Ordening en Milieubeheer,",
        "P. L. B. A. van Geel",
        "De Minister van Landbouw, Natuur en Voedselkwaliteit,",
        "C. P. Veerman",
        "Uitgegeven de vijfde september 2006",  # uitdag, uitmaand, uitjaar left out
        "De Minister van Justitie,",
        "J. P. H. Donner",
    ]
    dash = "\u2013"  # the table's en dash
    # The periods stand behind the empty first column, above their values (W87).
    assert f"| 06.00{dash}19.00 uur | 19.00{dash}22.00 uur | 22.00{dash}06.00 uur" in closing
    assert (
        "langtijdgemiddeld beoordelingsniveau op de gevel van een geluidgevoelige bestemming "
        "| 45 dB(A) | 40 dB(A) | 35 dB(A)"
    ) in closing


def test_sdu_conversion_renames_leaves_out_and_keeps_the_text_around() -> None:
    root = read_xml(
        b"<staatsbl><metadata><meta/></metadata><kop><titel>Staatsblad</titel></kop>"
        b"<frontm><versie/><stb><stbnr>1</stbnr></stb><intitule><soort>Wet</soort> van "
        b"1 mei 2006</intitule></frontm><body><art><kop><nr>Artikel 1</nr></kop>"
        b"<al>Een.</al><witreg/></art></body><backm><nawerk><uitgifte>"
        b"<uitgifte-regel>Uitgegeven</uitgifte-regel><uitdag>een</uitdag> na</uitgifte>"
        b"</nawerk></backm></staatsbl>",
        "test file",
    )
    body = sdu.to_publication_body(root)
    assert body.tag == "body"
    assert [child.tag for child in body] == ["frontm", "body", "backm"]
    assert [e.tag for e in body.iter() if e.tag in {"art", "artikel", "soort", "nadruk"}] == [
        "nadruk",
        "artikel",
    ]
    assert not {"metadata", "versie", "stb", "uitdag"} & {e.tag for e in body.iter()}
    uitgifte = body.find("backm/nawerk/uitgifte")
    assert uitgifte is not None
    assert "".join(uitgifte.itertext()) == "Uitgegeven na"  # the tail of uitdag is kept


def test_an_sdu_root_is_named_without_a_metadata_record(nl_op: RegisteredSource) -> None:
    """The SDU names come from the root alone, as a declaration would."""
    raw = rehint(golden(nl_op, "stcrt_sdu_article"), metadata=None)
    assert sniff(nl_op, raw) == STCART
    with pytest.raises(ParseError, match="metadata"):
        parse_raw(nl_op, raw)


_STCART_TAG = b'<stcart soort="reg" status="bewerkt" publtype="stct">'


def _article_with_root(nl_op: RegisteredSource, start_tag: bytes, end_tag: bytes) -> RawSnapshot:
    """The invented article with another root start and end tag."""
    raw = golden(nl_op, "stcrt_sdu_article")
    assert raw.body.count(_STCART_TAG) == 1
    assert raw.body.rstrip().endswith(b"</stcart>")
    body = raw.body.replace(_STCART_TAG, start_tag).rstrip()[: -len(b"</stcart>")] + end_tag
    return rehint(raw, body=body)


@pytest.mark.parametrize(
    "body",
    [
        pytest.param(b"<?xml version='1.0'?><!-- <stcart> --><nieuw-formaat/>", id="comment"),
        pytest.param(b"<?xml version='1.0'?><?note <stcart>?><nieuw-formaat/>", id="pi"),
        pytest.param(b"<![CDATA[<stcart>]]><nieuw-formaat/>", id="cdata"),
        pytest.param(b"tekst <stcart/>", id="text-first"),
    ],
)
def test_a_root_name_outside_the_root_start_tag_is_not_the_root(
    nl_op: RegisteredSource, body: bytes
) -> None:
    """The sniff reads the root the parser will see: a `<stcart>` in a comment, a processing
    instruction or a CDATA section, or after text, is not it, so these files are `<none>`
    (drift), not a known name that then fails to parse."""
    raw = rehint(golden(nl_op, "stcrt_sdu_article"), body=body)
    assert sniff(nl_op, raw) == UNDECLARED
    with pytest.raises(ParseError):
        parse_raw(nl_op, raw)


@pytest.mark.parametrize(
    ("start_tag", "end_tag"),
    [
        pytest.param(b'<x:stcart xmlns:x="urn:x">', b"</x:stcart>", id="prefixed"),
        pytest.param(b'<stcart xmlns="urn:x">', b"</stcart>", id="default-namespace"),
    ],
)
def test_an_sdu_root_in_a_namespace_stays_drift(
    nl_op: RegisteredSource, start_tag: bytes, end_tag: bytes
) -> None:
    raw = _article_with_root(nl_op, start_tag, end_tag)
    assert sniff(nl_op, raw) == UNDECLARED
    with pytest.raises(ParseError, match="not an officiele-publicatie"):
        parse_raw(nl_op, raw)


@pytest.mark.parametrize(
    ("start_tag", "match"),
    [
        pytest.param(
            b'<stcart xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
            b'xsi:schemaLocation="urn:x https://example.org/sdu.xsd">',
            "may declare a schema",
            id="xsi-schemaLocation",
        ),
        pytest.param(b'<stcart pad="' + b"x" * 4200 + b'">', "may declare a schema", id="padded"),
        pytest.param(
            b'<stcart xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
            b"xsi:noNamespaceSchemaLocation='https://example.org/op-xsd-2099-01-01/"
            b"op-xsd-2099-01-01.xsd'>",
            "may declare a schema",
            id="noNamespaceSchemaLocation",
        ),
    ],
)
def test_an_sdu_root_that_may_declare_a_schema_is_not_named_sdu(
    nl_op: RegisteredSource, start_tag: bytes, match: str
) -> None:
    """The SDU roots have rule C's gates: a schema location in any form, or a start tag
    past the first bytes, and the file is not `op-sdu/stcart/1.5` (it is `<none>`, or the
    unknown name of the XSD it declares) and `parse` refuses it."""
    raw = _article_with_root(nl_op, start_tag, b"</stcart>")
    name = sniff(nl_op, raw)
    assert name not in {*nl_op.config.schema_versions, *nl_op.config.refused_schema_versions}
    if b"noNamespaceSchemaLocation" not in start_tag:
        assert name == UNDECLARED
    with pytest.raises(ParseError, match=match):
        parse_raw(nl_op, raw)


@pytest.mark.parametrize(
    ("case", "collection"),
    [
        ("stcrt_sdu_article", "kst"),
        ("stcrt_sdu_article", "stb"),
        ("stb_sdu_besluit", "stcrt"),
        ("stb_sdu_besluit", "trb"),
    ],
)
def test_each_sdu_root_belongs_to_its_own_collection(
    nl_op: RegisteredSource, case: str, collection: str
) -> None:
    """`<stcart>` is the Staatscourant's, `<staatsbl>` the Staatsblad's: in any other
    collection the root is `<none>` and `parse` refuses it."""
    raw = rehint(golden(nl_op, case), collection=collection)
    assert sniff(nl_op, raw) == UNDECLARED
    with pytest.raises(ParseError, match="pre-2009"):
        parse_raw(nl_op, raw)
    assert sdu.COLLECTIONS == {"stcart": "stcrt", "staatsbl": "stb"}


@pytest.mark.parametrize(
    ("case", "name"), [("stcrt_sdu_article", STCART), ("stb_sdu_besluit", STAATSBL)]
)
def test_the_two_sdu_fixtures_still_sniff_and_parse(
    nl_op: RegisteredSource, case: str, name: str
) -> None:
    raw = golden(nl_op, case)
    assert sniff(nl_op, raw) == name
    assert parse_raw(nl_op, raw).expression.schema_version == name


_VERSIONS = {
    "stcrt_sdu_article": b'<versie dtd="1.5" conv="$Revision: 1.5 $__0" markup="hxa"/>',
    "stb_sdu_besluit": b'<versie dtd="axml_1.8" conv="vrrm_1.12" markup="V"/>',
}


def _with_versie(nl_op: RegisteredSource, case: str, versie: bytes) -> RawSnapshot:
    raw = golden(nl_op, case)
    assert raw.body.count(_VERSIONS[case]) == 1
    return rehint(raw, body=raw.body.replace(_VERSIONS[case], versie))


@pytest.mark.parametrize(
    ("case", "name"),
    [("stcrt_sdu_article", STCART), ("stb_sdu_besluit", STAATSBL)],
)
def test_each_sdu_root_is_named_with_its_dtd_version(
    nl_op: RegisteredSource, case: str, name: str
) -> None:
    """The name carries the DTD version from `frontm/versie/@dtd`, the one seen in the
    source (`1.5` for the article, `axml_1.8` for the Staatsblad issue)."""
    raw = golden(nl_op, case)
    root = read_xml(raw.body, "fixture")
    versie = root.find("frontm/versie")
    assert versie is not None
    assert name == f"op-sdu/{root.tag}/{versie.get('dtd')}"
    assert sniff(nl_op, raw) == name
    assert parse_raw(nl_op, raw).expression.schema_version == name


@pytest.mark.parametrize("case", ["stcrt_sdu_article", "stb_sdu_besluit"])
@pytest.mark.parametrize(
    "versie",
    [
        pytest.param(b'<versie dtd="9.9"/>', id="other-version"),
        pytest.param(b'<versie dtd="axml_2.0"/>', id="axml-2"),
        pytest.param(b"<versie/>", id="no-dtd"),
        pytest.param(b"", id="no-versie"),
        pytest.param(b"<!-- -->", id="after-a-comment"),
    ],
)
def test_an_sdu_file_of_another_or_no_dtd_version_stays_drift(
    nl_op: RegisteredSource, case: str, versie: bytes
) -> None:
    """Another DTD version may name its elements otherwise (an article not called `art`
    would quietly become a text block), so it is `<none>` and `parse` refuses it; so is a
    file with no `versie`, or one the sniff cannot be sure is the parser's first."""
    if versie == b"<!-- -->":  # the right version, but after a comment
        versie += _VERSIONS[case]
    raw = _with_versie(nl_op, case, versie)
    assert sniff(nl_op, raw) == UNDECLARED
    with pytest.raises(ParseError, match="DTD version"):
        parse_raw(nl_op, raw)


def test_the_other_roots_version_is_not_enough(nl_op: RegisteredSource) -> None:
    """Each root has its own version: a Staatsblad issue claiming the article's `1.5`, or
    the reverse, is not named."""
    stb = _with_versie(nl_op, "stb_sdu_besluit", b'<versie dtd="1.5"/>')
    stcrt = _with_versie(nl_op, "stcrt_sdu_article", b'<versie dtd="axml_1.8"/>')
    for raw in (stb, stcrt):
        assert sniff(nl_op, raw) == UNDECLARED
        with pytest.raises(ParseError, match="DTD version"):
            parse_raw(nl_op, raw)


# --- C: an officiele-publicatie that declares nothing ------------------------------------- #


def test_an_undeclared_notice_parses_with_its_invented_signer(nl_op: RegisteredSource) -> None:
    document = parse_raw(nl_op, golden(nl_op, "stcrt_undeclared_aanwijzing"))
    text = lines(document, "tekst-1")
    assert text[0].startswith("Aanwijzingsbesluit Buitengewoon Opsporingsambtenaren")
    assert text[-2:] == ["De burgemeester,", "drs. X. Voorbeeld"]


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"Even geduld, uw browser wordt gecontroleerd.",
        b"<html><body><p>Niet gevonden</p></body></html>",
        b'<?xml version="1.0"?><staatscourant><al>Zonder root</al></staatscourant>',
        b"<officiele-publicatie-v2><staatscourant/></officiele-publicatie-v2>",
        b'<!DOCTYPE officiele-publicatie SYSTEM "x.dtd"><officiele-publicatie>'
        b"<staatscourant><al>Tekst</al></staatscourant></officiele-publicatie>",
        b'<officiele-publicatie><!ENTITY x "y"><staatscourant/></officiele-publicatie>',
    ],
    ids=["empty", "not xml", "html", "body without its root", "another root", "doctype", "entity"],
)
def test_anything_but_an_undeclared_officiele_publicatie_stays_drift(
    nl_op: RegisteredSource, body: bytes
) -> None:
    raw = rehint(golden(nl_op, "stcrt_undeclared_aanwijzing"), body=body)
    assert sniff(nl_op, raw) == UNDECLARED
    assert UNDECLARED not in nl_op.config.schema_versions
    with pytest.raises(ParseError):
        parse_raw(nl_op, raw)


def test_an_undeclared_file_without_a_metadata_record_stays_drift(
    nl_op: RegisteredSource,
) -> None:
    raw = rehint(golden(nl_op, "stcrt_undeclared_aanwijzing"), metadata=None)
    assert sniff(nl_op, raw) == UNDECLARED


def _with_entries(raw: RawSnapshot, *entries: list[str]) -> RawSnapshot:
    record = raw.ref.hints["metadata"]
    assert isinstance(record, list)
    added: list[JsonValue] = [list[JsonValue](entry) for entry in entries]
    return rehint(raw, metadata=[*record, *added])


RUBRIEK = ["DC.type", "OVERHEIDop.Rubriek", INSOLVENCY_RUBRIEK]
CONFIGURATIE = [
    "OVERHEIDop.configuratie",
    "",
    "https://repository.officiele-overheidspublicaties.nl/MasterConfiguraties/"
    "MC-OEP-StcrtOprofJurKenFail-Web/1.0/xml/x.xml",
]


def test_the_insolvency_rule_comes_first(nl_op: RegisteredSource) -> None:
    raw = _with_entries(golden(nl_op, "stcrt_undeclared_aanwijzing"), RUBRIEK, CONFIGURATIE)
    assert sniff(nl_op, raw) == INSOLVENCY_LIST
    assert parse_raw(nl_op, raw).expression.schema_version == INSOLVENCY_LIST


@pytest.mark.parametrize(
    "start_tag",
    [
        pytest.param(
            b"<officiele-publicatie " + _XSI + b' xsi:schemaLocation="urn:new new.xsd">',
            id="xsi-schemaLocation",
        ),
        pytest.param(b'<officiele-publicatie pad="' + b"x" * 4200 + b'">', id="padded"),
    ],
)
def test_an_insolvency_list_that_may_declare_a_schema_stays_drift(
    nl_op: RegisteredSource, start_tag: bytes
) -> None:
    """The insolvency rule (W31) has rule C's gates: a list whose root carries a schema
    location in any form, or whose start tag runs past the first bytes, is `<none>`, and
    `parse` refuses it, so a new list schema is not hidden under the old name."""
    raw = _with_entries(golden(nl_op, "stcrt_undeclared_aanwijzing"), RUBRIEK, CONFIGURATIE)
    raw = _with_root(raw, start_tag)
    assert sniff(nl_op, raw) == UNDECLARED
    with pytest.raises(ParseError, match="may declare a schema"):
        parse_raw(nl_op, raw)


@pytest.mark.parametrize(
    "entries",
    [[RUBRIEK], [CONFIGURATIE], [RUBRIEK, ["DC.type", "OVERHEIDop.Rubriek", "overige"]]],
    ids=["rubriek only", "configuratie only", "insolvency and another rubriek"],
)
def test_a_file_that_is_partly_an_insolvency_list_stays_drift(
    nl_op: RegisteredSource, entries: list[list[str]]
) -> None:
    """A list the repository changed or broke is not hidden under the general name."""
    raw = _with_entries(golden(nl_op, "stcrt_undeclared_aanwijzing"), *entries)
    assert sniff(nl_op, raw) == UNDECLARED
    with pytest.raises(ParseError, match="partly a Staatscourant insolvency list"):
        parse_raw(nl_op, raw)


@pytest.mark.parametrize("collection", ["kst", "stb", "trb", "h-tk"])
def test_an_undeclared_file_of_another_collection_stays_drift(
    nl_op: RegisteredSource, collection: str
) -> None:
    """Rule C is the Staatscourant's only: the same shape in another collection is
    `<none>`, and `parse` refuses it."""
    raw = rehint(golden(nl_op, "stcrt_undeclared_aanwijzing"), collection=collection)
    assert sniff(nl_op, raw) == UNDECLARED
    with pytest.raises(ParseError, match="only a Staatscourant publication may"):
        parse_raw(nl_op, raw)


def _with_root(raw: RawSnapshot, start_tag: bytes) -> RawSnapshot:
    """The undeclared notice with another root start tag."""
    assert raw.body.startswith(b"<officiele-publicatie>")
    return rehint(raw, body=start_tag + raw.body[len(b"<officiele-publicatie>") :])


@pytest.mark.parametrize(
    "start_tag",
    [
        pytest.param(
            b"<officiele-publicatie "
            + _XSI
            + b" xsi:schemaLocation='urn:x "
            + _UNKNOWN_XSD
            + b"'>",
            id="xsi-schemaLocation",
        ),
        pytest.param(
            b"<officiele-publicatie "
            + _XSI
            + b' xsi:schemaLocation = "urn:x '
            + _UNKNOWN_XSD
            + b'">',
            id="schemaLocation-spaced",
        ),
        pytest.param(
            b'<officiele-publicatie pad="'
            + b"x" * 4200
            + b'" '
            + _XSI
            + b' xsi:noNamespaceSchemaLocation="'
            + _UNKNOWN_XSD
            + b'">',
            id="declaration-past-the-window",
        ),
        pytest.param(
            b'<officiele-publicatie pad="' + b"x" * 4200 + b'">',
            id="start-tag-past-the-window",
        ),
    ],
)
def test_a_staatscourant_file_with_a_schema_location_rule_c_cannot_see_stays_drift(
    nl_op: RegisteredSource, start_tag: bytes
) -> None:
    """Rule C applies only to a root start tag that closes within the first 4096 bytes and
    carries no schema location in any form; anything else is `<none>`, and `parse` refuses
    it too, so a new schema is never hidden as an undeclared notice."""
    raw = _with_root(golden(nl_op, "stcrt_undeclared_aanwijzing"), start_tag)
    assert sniff(nl_op, raw) == UNDECLARED
    with pytest.raises(ParseError, match=r"does not (read|know)"):
        parse_raw(nl_op, raw)


@pytest.mark.parametrize(
    "start_tag",
    [
        pytest.param(
            b"<officiele-publicatie "
            + _XSI
            + b" xsi:noNamespaceSchemaLocation='"
            + _UNKNOWN_XSD
            + b"'>",
            id="single-quoted",
        ),
        pytest.param(
            b"<officiele-publicatie "
            + _XSI
            + b' xsi:noNamespaceSchemaLocation = "'
            + _UNKNOWN_XSD
            + b'">',
            id="spaced",
        ),
        pytest.param(
            b'<officiele-publicatie noNamespaceSchemaLocation="' + _UNKNOWN_XSD + b'">',
            id="unprefixed",
        ),
    ],
)
def test_another_spelling_of_the_declaration_is_read_as_one(
    nl_op: RegisteredSource, start_tag: bytes
) -> None:
    """A single-quoted, spaced or unprefixed `noNamespaceSchemaLocation` is read like the
    double-quoted `xsi:` one: an unknown XSD is its own unknown name (drift, as for any new
    schema), never `op-undeclared/officiele-publicatie`, and `parse` refuses it."""
    notice = golden(nl_op, "stcrt_undeclared_aanwijzing")
    plain = b"<officiele-publicatie " + _XSI + b' xsi:noNamespaceSchemaLocation="'
    name = sniff(nl_op, _with_root(notice, start_tag))
    assert name == sniff(nl_op, _with_root(notice, plain + _UNKNOWN_XSD + b'">'))
    assert name not in {*nl_op.config.schema_versions, *nl_op.config.refused_schema_versions}
    with pytest.raises(ParseError, match=r"does not (read|know)"):
        parse_raw(nl_op, _with_root(notice, start_tag))


def test_the_real_undeclared_notice_still_sniffs_as_one(nl_op: RegisteredSource) -> None:
    assert sniff(nl_op, golden(nl_op, "stcrt_undeclared_aanwijzing")) == UNDECLARED_PUBLICATION


# --- authoritative from 1 July 2009 (owner's decision, 2026-12-24) ------------------------ #


def _published(raw: RawSnapshot, day: str, collection: str) -> RawSnapshot:
    record = raw.ref.hints["metadata"]
    assert isinstance(record, list)
    kept: list[JsonValue] = [
        entry
        for entry in record
        if not (isinstance(entry, list) and entry[0] in {"DCTERMS.available", "DCTERMS.issued"})
    ]
    available: list[JsonValue] = ["DCTERMS.available", "DCTERMS.W3CDTF", day]
    return rehint(raw, collection=collection, metadata=[*kept, available])


@pytest.mark.parametrize("collection", ["stb", "stcrt", "trb"])
@pytest.mark.parametrize(("day", "authoritative"), [("2009-06-30", False), ("2009-07-01", True)])
def test_a_gazette_is_authoritative_from_1_july_2009_by_its_publication_date(
    nl_op: RegisteredSource, collection: str, day: str, authoritative: bool
) -> None:
    """The electronic edition became the authentic one on 1 July 2009 (Wet elektronische
    bekendmaking). The publication date decides, not when the file was fetched."""
    raw = _published(golden(nl_op, "stb_decree"), day, collection)
    document = parse_raw(nl_op, raw)
    assert document.expression.published_on == date.fromisoformat(day)
    assert document.expression.authoritative is authoritative


@pytest.mark.parametrize("day", ["2009-06-30", "2009-07-01", "2026-12-01"])
def test_parliamentary_papers_are_never_authoritative(nl_op: RegisteredSource, day: str) -> None:
    raw = _published(golden(nl_op, "stb_decree"), day, "kst")
    assert parse_raw(nl_op, raw).expression.authoritative is False


# --- B: the editing-tool export ------------------------------------------------------------ #


@pytest.mark.parametrize(
    ("root", "name"),
    [
        (TANGELO_ROOT, TANGELO_SCHEMA),
        (b'<document xmlns="http://www.tangelo.nl">', TANGELO_SCHEMA),
        (b"<x:document locale='nl' xmlns:x='http://www.tangelo.nl'>", TANGELO_SCHEMA),
        (b'<tan:document xmlns:tan="http://example.org/tangelo">', UNDECLARED),
        (b'<tan:document xmlns:other="http://www.tangelo.nl" xmlns:tan="urn:x">', UNDECLARED),
        (b"<document>", UNDECLARED),
        (b'<tan:documents xmlns:tan="http://www.tangelo.nl">', UNDECLARED),
        (b'<document xmlns="http://www.tangelo.nl.example">', UNDECLARED),
        (b'<tan:document xmlns="http://www.tangelo.nl" xmlns:tan="urn:x">', UNDECLARED),
    ],
    ids=[
        "prefix",
        "default namespace",
        "other prefix",
        "other namespace",
        "unbound",
        "none",
        "documents",
        "other default namespace",
        "default tangelo, prefix elsewhere",
    ],
)
def test_only_a_document_root_in_the_tangelo_namespace_is_the_export(
    nl_op: RegisteredSource, root: bytes, name: str
) -> None:
    end = b"</" + root[1:].split(b" ", 1)[0].rstrip(b">") + b">"
    body = b'\xef\xbb\xbf<?xml version="1.0" encoding="utf-8"?>\r\n' + root + b"<p>x</p>" + end
    raw = rehint(golden(nl_op, REFUSED_CASE), body=body)
    assert sniff(nl_op, raw) == name
    with pytest.raises(ParseError, match=TANGELO_REFUSED if name == TANGELO_SCHEMA else "root"):
        parse_raw(nl_op, raw)


# --- the "extern" rule (W40 review note 1) ------------------------------------------------- #


@pytest.mark.parametrize(
    "location",
    [
        "http://schema.sdu.nl/schemas/koop/xsd/op-xsd-transitie/extern/2014-05-15/op-xsd-2099-01-01.xsd",
        "http://schema.sdu.nl/schemas/koop/xsd/op-xsd-transitie/extern/2014-05-15/other.xsd",
        "http://schema.sdu.nl/schemas/koop/xsd/op-xsd-transitie/extern/2014-05-15/op-xsd-2014-05-15.xml",
    ],
)
def test_a_dated_extern_path_with_another_file_name_stays_whole_and_is_drift(
    nl_op: RegisteredSource, location: str
) -> None:
    assert schema_from_location(location) == location
    raw = golden(nl_op, "stcrt_circulaire_transitie")
    good = b"http://schema.sdu.nl/schemas/koop/xsd/op-xsd-transitie/extern/2014-05-15/op-xsd-2014-05-15.xsd"
    assert good in raw.body
    drifted = rehint(raw, body=raw.body.replace(good, location.encode()))
    assert sniff(nl_op, drifted) == location
    assert location not in nl_op.config.schema_versions

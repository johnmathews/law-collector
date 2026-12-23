"""The Staatscourant formats hand run 3 could not parse (2026-12-17, W31).

Run 3 fetched 648 publications and failed 217, every one a Staatscourant notice in a
format the parser refused: the oproepingen schema (three spellings of two versions), the
2012 `op-xsd` schemas, a court's insolvency list that declares no schema, and STOP, the
format of publications delivered through the LVBB (docs/sources/nl-op.md §5). The golden
fixtures of the invented cases hold made-up names; their `note` says so.

Drift detection is how the service notices a format change, so every file must name what
it is: a file that declares nothing is accepted as a recognised insolvency list, and a file
that is only partly one counts as drift under `<none>` (attempt 2 of W31). Since W43 any
other `officiele-publicatie` that declares nothing has a name of its own
(`test_op_w43_shapes.py`).
"""

from datetime import date

import pytest
from pydantic import JsonValue

from lawc.collectors.base import NormalizedDocument, ParseError, RawSnapshot
from lawc.collectors.nl_op.publication import (
    declared_schema,
    parse_publication,
    schema_from_location,
)
from lawc.collectors.registry import RegisteredSource
from lawc.runs.replay import fixtures_of
from lawc.runs.service import _Tally

STOP_NOTICE = "stop-uitlevering/1.2.0/Kennisgeving-1.3.0"
STOP_REGULATION = "stop-uitlevering/1.2.0/BesluitKlassiek"
STOP_COMPACT = "stop-uitlevering/1.2.0/BesluitCompact"
INSOLVENCY = "op-undeclared/stcrt-insolventies"
UNDECLARED = "<none>"
INSOLVENCY_RUBRIEK = "faillissement, surseance van betaling of schuldsanering"


def golden(nl_op: RegisteredSource, case: str) -> RawSnapshot:
    [fixture] = [f for f in fixtures_of(nl_op) if f.name == case]
    return fixture.raw_snapshot()


def parse(nl_op: RegisteredSource, case: str) -> NormalizedDocument:
    return parse_publication(golden(nl_op, case), schema_versions=nl_op.config.schema_versions)


def sniff(nl_op: RegisteredSource, raw: RawSnapshot) -> str | None:
    """What the run tallies for `raw` (`declared_schema_version`)."""
    return nl_op.create().declared_schema_version(raw)


def rehint(raw: RawSnapshot, *, body: bytes | None = None, **hints: JsonValue) -> RawSnapshot:
    """`raw` with another body and some of its reference's hints replaced."""
    ref = raw.ref.model_copy(update={"hints": {**raw.ref.hints, **hints}})
    return RawSnapshot.from_bytes(
        ref,
        raw.body if body is None else body,
        source_url=raw.source_url,
        retrieved_at=raw.retrieved_at,
    )


def lines(document: NormalizedDocument, path: str) -> list[str]:
    [provision] = [p for p in document.provisions if p.path == path]
    return provision.text.split("\n")


# --- schema versions ----------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("location", "version"),
    [
        # The oproepingen schema: a bare file name (two dates), or the repository URL.
        (
            "oproepingen_schema_2014-04-22_hoofdstroom.xsd",
            "oproepingen_schema_hoofdstroom/2014-04-22",
        ),
        (
            "oproepingen_schema_2014-04-28_hoofdstroom.xsd",
            "oproepingen_schema_hoofdstroom/2014-04-28",
        ),
        (
            "http://technische-documentatie.oep.overheid.nl/repository/schemas/"
            "oproepingen_schema_hoofdstroom/2014-04-28/xsd/oproepingen_schema_2014-04-28_hoofdstroom.xsd",
            "oproepingen_schema_hoofdstroom/2014-04-28",
        ),
        # The 2012 schemas: a URL without a file.
        ("http://technische-documentatie.oep.overheid.nl/schema/op-xsd-2012-2", "op-xsd/2012-2"),
        ("http://technische-documentatie.oep.overheid.nl/schema/op-xsd-2012-3", "op-xsd/2012-3"),
        # Unchanged: the repository's own XSDs, and any other shape stays whole.
        (
            "https://repository.officiele-overheidspublicaties.nl/Schema/OP/2020-10-12/xsd/OP.xsd",
            "OP/2020-10-12",
        ),
        ("elsewhere/schema.xsd", "elsewhere/schema.xsd"),
        ("op-xsd-2012-3.xsd", "op-xsd-2012-3.xsd"),
    ],
)
def test_each_spelling_of_a_schema_names_one_version(location: str, version: str) -> None:
    assert schema_from_location(location) == version


def test_the_sniff_names_stop_by_its_text_model_and_an_insolvency_list_by_its_kind(
    nl_op: RegisteredSource,
) -> None:
    assert sniff(nl_op, golden(nl_op, "stcrt_stop_kennisgeving")) == STOP_NOTICE
    assert sniff(nl_op, golden(nl_op, "stcrt_stop_regeling")) == STOP_REGULATION
    assert sniff(nl_op, golden(nl_op, "stcrt_stop_compact")) == STOP_COMPACT
    assert sniff(nl_op, golden(nl_op, "stcrt_insolventies")) == INSOLVENCY
    assert sniff(nl_op, golden(nl_op, "stcrt_oproeping_exploot")) == (
        "oproepingen_schema_hoofdstroom/2014-04-22"
    )
    # The bytes alone still say only what the file declares.
    assert declared_schema(golden(nl_op, "stcrt_insolventies").body) is None


# --- the oproepingen and the 2012 schemas ------------------------------------------------- #


@pytest.mark.parametrize(
    ("case", "version"),
    [
        ("stcrt_oproeping_exploot", "oproepingen_schema_hoofdstroom/2014-04-22"),
        ("stcrt_oproeping_curatele", "oproepingen_schema_hoofdstroom/2014-04-28"),
        ("stcrt_omgevingsmelding", "op-xsd/2012-3"),
    ],
)
def test_a_notice_is_one_authoritative_staatscourant_block(
    nl_op: RegisteredSource, case: str, version: str
) -> None:
    document = parse(nl_op, case)
    assert document.work.type == "staatscourant"
    assert document.expression.schema_version == version
    assert document.expression.authoritative is True
    assert [p.path for p in document.provisions] == ["tekst-1"]


def test_an_oproeping_keeps_its_lines_and_its_metadata_record(nl_op: RegisteredSource) -> None:
    document = parse(nl_op, "stcrt_oproeping_exploot")
    text = lines(document, "tekst-1")
    assert text[0] == "Openbaar exploot"
    assert text[1].startswith("Op 9 december 2026 heeft mr. A.B. Voorbeeld")
    assert text[-4:] == [
        "Deurwaarderskantoor Voorbeeld",
        "Proefweg 1,",
        "1234 AB Voorbeeldstad.",
        "Dossier 20260000",
    ]
    assert document.expression.published_on == date(2026, 12, 15)
    record = document.expression.metadata["record"]
    assert isinstance(record, list)
    assert [
        "DC.type",
        "OVERHEIDop.Rubriek",
        "deurwaardersexploot of betekening Belastingdienst",
    ] in (record)


def test_a_permit_notice_keeps_its_list_item(nl_op: RegisteredSource) -> None:
    text = lines(parse(nl_op, "stcrt_omgevingsmelding"), "tekst-1")
    assert "- Ontgraven, verplaatsen of toepassen van grond of baggerspecie in de Noordzee" in text


def test_royal_honours_are_an_article_with_its_table(nl_op: RegisteredSource) -> None:
    document = parse(nl_op, "stcrt_onderscheidingen")
    assert document.expression.schema_version == "op-xsd/2012-2"
    assert [(p.path, p.heading) for p in document.provisions] == [
        ("tekst-1", None),
        ("artikel@1", "Werk en Participatie"),
    ]
    assert lines(document, "artikel@1")[1].startswith("1 december 2026 | 2026000000 | Lid in")


# --- no declared schema ------------------------------------------------------------------- #


def test_an_insolvency_list_without_a_schema_parses_in_its_sections(
    nl_op: RegisteredSource,
) -> None:
    document = parse(nl_op, "stcrt_insolventies")
    assert document.expression.schema_version == INSOLVENCY
    assert [(p.path, p.heading) for p in document.provisions] == [
        ("tekst-1", None),
        ("divisie@1", "neerlegging slotuitdelingslijst in schuldsaneringen"),
        ("divisie@2", "einde faillissementen"),
        ("divisie@3", "Algemene informatie"),
    ]
    assert lines(document, "tekst-1") == [
        "Faillissementen, surseances en schuldsaneringen",
        "Rechtbank Amsterdam",
        "Parnassusweg 280",
    ]
    assert lines(document, "divisie@2")[0] == "door verbindende uitdelingslijst"
    assert lines(document, "divisie@2")[1].startswith("- Door verbindende uitdelingslijst")


def _without(record: JsonValue, name: str) -> list[JsonValue]:
    assert isinstance(record, list)
    return [entry for entry in record if not (isinstance(entry, list) and entry[0] == name)]


def _undeclared_variants(raw: RawSnapshot) -> dict[str, RawSnapshot]:
    """The insolvency fixture, changed so that it is no longer recognisably one."""
    record = raw.ref.hints["metadata"]
    other = "https://repository.officiele-overheidspublicaties.nl/MasterConfiguraties/MC-OEP-StcrtOverig-Web/1.0/xml/x.xml"
    return {
        "another rubriek": rehint(
            raw,
            metadata=[*_without(record, "DC.type"), ["DC.type", "OVERHEIDop.Rubriek", "overige"]],
        ),
        "another configuratie": rehint(
            raw,
            metadata=[
                *_without(record, "OVERHEIDop.configuratie"),
                ["OVERHEIDop.configuratie", "", other],
            ],
        ),
        "no configuratie": rehint(raw, metadata=_without(record, "OVERHEIDop.configuratie")),
        "another collection": rehint(raw, collection="stb"),
    }


@pytest.mark.parametrize(
    "variant", ["another rubriek", "another configuratie", "no configuratie", "another collection"]
)
def test_a_file_without_a_schema_that_is_not_an_insolvency_list_is_drift_and_refused(
    nl_op: RegisteredSource, variant: str
) -> None:
    raw = _undeclared_variants(golden(nl_op, "stcrt_insolventies"))[variant]
    assert sniff(nl_op, raw) == UNDECLARED
    assert UNDECLARED not in nl_op.config.schema_versions
    with pytest.raises(ParseError, match="declares no schema"):
        parse_publication(raw, schema_versions=nl_op.config.schema_versions)


def test_the_run_counts_an_undeclared_file_as_drift_and_nothing_else(
    nl_op: RegisteredSource,
) -> None:
    """The run's own tally (`lawc.runs.service`): every fixture that parses names a
    declared version; the undeclared file is the only drift."""
    tally = _Tally(source=nl_op, run_id=0, sink=None)
    for fixture in fixtures_of(nl_op):
        if "parse_error" not in str(fixture.expected()):
            tally.note_version(sniff(nl_op, fixture.raw_snapshot()))
    undeclared = _undeclared_variants(golden(nl_op, "stcrt_insolventies"))["another rubriek"]
    tally.note_version(sniff(nl_op, undeclared))
    assert tally.drift() == {UNDECLARED: 1}
    assert tally.schema_versions[INSOLVENCY] == 1


@pytest.mark.parametrize(
    "body",
    [
        b"<!DOCTYPE html><html><body>Even geduld</body></html>",
        b'<?xml version="1.0"?><events dag="2026-12-14"/>',
        b"<staatscourant><kop><titel>Faillissementen</titel></kop></staatscourant>",
        b'\xef\xbb\xbf<?xml version="1.0"?><!-- x --><OfficielePublicatie/>',
    ],
    ids=["html error page", "other xml", "body without its root", "another root"],
)
def test_an_insolvency_hinted_file_that_is_not_an_officiele_publicatie_is_drift(
    nl_op: RegisteredSource, body: bytes
) -> None:
    """The name comes from the metadata only for a file whose root is right; anything
    else under the same hints is `<none>`, so a broken list cannot hide below the 5%
    failure limit."""
    raw = rehint(golden(nl_op, "stcrt_insolventies"), body=body)
    assert sniff(nl_op, raw) == UNDECLARED


def _rubrieken(raw: RawSnapshot, *rubrieken: str) -> RawSnapshot:
    record = [
        entry for entry in _without(raw.ref.hints["metadata"], "DC.type") if isinstance(entry, list)
    ]
    entries: list[JsonValue] = [["DC.type", "OVERHEIDop.Rubriek", r] for r in rubrieken]
    return rehint(raw, metadata=[*record, *entries])


@pytest.mark.parametrize(
    ("rubrieken", "name"),
    [
        ((INSOLVENCY_RUBRIEK,), INSOLVENCY),
        ((INSOLVENCY_RUBRIEK, INSOLVENCY_RUBRIEK), INSOLVENCY),
        ((INSOLVENCY_RUBRIEK, "overige overheidsinformatie"), UNDECLARED),
        (("overige overheidsinformatie", INSOLVENCY_RUBRIEK), UNDECLARED),
        ((), UNDECLARED),
    ],
)
def test_every_rubriek_of_an_insolvency_list_must_be_the_insolvency_one(
    nl_op: RegisteredSource, rubrieken: tuple[str, ...], name: str
) -> None:
    """Not the first or the last entry: all of them, and at least one. A list that also
    carries another rubriek is a new shape, read before it is accepted."""
    raw = _rubrieken(golden(nl_op, "stcrt_insolventies"), *rubrieken)
    assert sniff(nl_op, raw) == name
    if name == UNDECLARED:
        with pytest.raises(ParseError, match="declares no schema"):
            parse_publication(raw, schema_versions=nl_op.config.schema_versions)
    else:
        assert parse_publication(raw, schema_versions=nl_op.config.schema_versions)


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (b"<officiele-publicatie><metadata/></officiele-publicatie>", "no body"),
        (
            b"<officiele-publicatie><staatscourant><al> </al></staatscourant>"
            b"</officiele-publicatie>",
            "no text",
        ),
    ],
)
def test_an_insolvency_list_without_a_body_or_text_is_refused(
    nl_op: RegisteredSource, body: bytes, message: str
) -> None:
    raw = rehint(golden(nl_op, "stcrt_insolventies"), body=body)
    with pytest.raises(ParseError, match=message):
        parse_publication(raw, schema_versions=nl_op.config.schema_versions)


# --- STOP --------------------------------------------------------------------------------- #


def test_a_stop_notice_is_one_block_without_the_masthead(nl_op: RegisteredSource) -> None:
    document = parse(nl_op, "stcrt_stop_kennisgeving")
    assert document.expression.schema_version == STOP_NOTICE
    assert document.expression.source_format == "stop-xml"
    assert document.work.native_id == "stcrt-2026-45148"
    assert document.expression.published_on == date(2026, 12, 16)
    text = lines(document, "tekst-1")
    assert [p.path for p in document.provisions] == ["tekst-1"]
    assert text[0].startswith("Kennisgeving aanwijzingsbesluit Natura 2000-gebied Krammer-Volkerak")
    assert "Wie mag beroep instellen" in text
    assert "Officiële uitgave van het Koninkrijk der Nederlanden sinds 1814." not in text
    # A reference continues its line.
    assert any(
        line.endswith(
            "(arrondissementen): https://www.rechtspraak.nl/organisatie-en-contact/"
            "organisatie/rechtbanken."
        )
        for line in text
    )


def test_a_recorded_stop_regulation_has_its_articles(nl_op: RegisteredSource) -> None:
    document = parse(nl_op, "stcrt_stop_regeling")
    assert document.expression.schema_version == STOP_REGULATION
    assert [(p.path, p.number) for p in document.provisions] == [
        ("tekst-1", None),
        ("artikel-I", "I"),
        ("artikel-II", "II"),
        ("tekst-2", None),
    ]
    assert lines(document, "tekst-1")[0].startswith(
        "Regeling van de Minister van Landbouw, Visserij, Voedselzekerheid en Natuur"
    )
    assert lines(document, "artikel-II") == [
        "Deze regeling treedt in werking met ingang van 1 februari 2027."
    ]


def test_a_stop_besluit_compact_has_its_articles_between_the_preamble_and_the_closing(
    nl_op: RegisteredSource,
) -> None:
    """`stcrt-2026-45465`, the file that quarantined the backfill probe of 2026-12-17
    (W39): a draft project decision whose text model is `BesluitCompact`. Its parts sit
    directly under the text model, without `BesluitKlassiek`'s `RegelingKlassiek`."""
    document = parse(nl_op, "stcrt_stop_compact")
    assert document.expression.schema_version == STOP_COMPACT
    assert document.expression.source_format == "stop-xml"
    assert document.work.native_id == "stcrt-2026-45465"
    assert document.work.type == "staatscourant"
    assert document.expression.title == "Ontwerp-Projectbesluit KRW IJssel, maatregelen Fraterwaard"
    assert document.expression.published_on == date(2026, 12, 17)
    # The amending article (WijzigArtikel) and the article are units, as in BesluitKlassiek.
    assert [(p.path, p.number) for p in document.provisions] == [
        ("tekst-1", None),
        ("artikel-1", "1"),
        ("artikel-2", "2"),
        ("tekst-2", None),
    ]
    assert all(p.text.strip() for p in document.provisions)
    assert lines(document, "tekst-1") == [
        "Ontwerp-Projectbesluit KRW IJssel, maatregelen Fraterwaard",
        "De Minister van Infrastructuur en Waterstaat,",
        "Besluit:",
    ]
    assert lines(document, "artikel-1")[0].startswith(
        "Op grond van artikel 5.44, eerste lid van de Omgevingswet wordt het Projectbesluit"
    )
    assert lines(document, "artikel-2") == [
        "Het projectbesluit treedt in werking 4 weken na de dag van bekendmaking."
    ]


def test_a_besluit_compact_keeps_its_annex_and_motivation_after_the_closing(
    nl_op: RegisteredSource,
) -> None:
    """The annex (`WijzigBijlage`) and the motivation (`Motivering`) follow the closing in
    one block, as `BesluitKlassiek`'s explanatory note (`Toelichting`) does: a STOP
    `Divisie` is not a unit, so neither is split."""
    document = parse(nl_op, "stcrt_stop_compact")
    text = lines(document, "tekst-2")
    assert text[:4] == [
        "Aldus besloten op [datum],",
        "De Minister van Infrastructuur en Waterstaat",
        "Namens deze de (waarnemend) hoofdingenieur-directeur Rijkswaterstaat Oost-Nederland,",
        "Mevrouw mr. X. Voorbeeld",  # the fixture's placeholder for the signing official
    ]
    annex, motivation = text.index("Bijlage"), text.index("Besluit Motivering")
    assert annex < text.index("1. Projectbesluit en projectgebied") < motivation
    assert motivation < text.index("1. Inleiding") < text.index("2.2. Mer-beoordeling")
    assert text[-1].startswith("Voorafgaand aan het vaststellen van het projectbesluit")
    assert not [p for p in document.provisions if p.path.startswith("divisie")]
    assert "Staatscourant" not in text  # the masthead (Bladaanduiding) is left out


@pytest.mark.parametrize("element", ["strong", "ExtIoRef"])
def test_stop_inline_emphasis_and_references_continue_their_line(
    nl_op: RegisteredSource, element: str
) -> None:
    """`<strong>` opens each list item of the annex; it, like a reference to an
    information object (`ExtIoRef`), is part of its sentence, not a line of its own."""
    raw = golden(nl_op, "stcrt_stop_compact")
    body = raw.body.replace(
        b"<strong>Aanleg van een strang. </strong>",
        f'<{element} ref="x">Aanleg van een strang. </{element}>'.encode(),
    )
    document = parse_publication(
        stop_snapshot(nl_op, body, case="stcrt_stop_compact"),
        schema_versions=nl_op.config.schema_versions,
    )
    text = lines(document, "tekst-2")
    assert (
        "Aanleg van een strang. Er wordt een strang (eenzijdig aangetakte watergang) gegraven."
        in text
    )
    assert (
        "Aanleg van een instroomopening. De strang is bereikbaar via een automatisch regelbaar "
        "inlaatwerk in de zomerkade, bestaande uit een duiker."
    ) in text


def _stop(body: str, version: str | None = "1.2.0") -> bytes:
    attribute = "" if version is None else f'schemaversie="{version}" '
    return (
        f"<OfficielePublicatie {attribute}"
        'xmlns="https://standaarden.overheid.nl/lvbb/stop/uitlevering/">'
        '<OfficielePublicatieMetadata xmlns="https://standaarden.overheid.nl/stop/imop/data/">'
        "<officieleTitel>Regeling</officieleTitel></OfficielePublicatieMetadata>"
        f"{body}</OfficielePublicatie>"
    ).encode()


_TEXT = 'xmlns="https://standaarden.overheid.nl/stop/imop/tekst/"'
# An invented ministerial regulation in the shape of stcrt-2026-45311 (480 KB, not
# committed): an amending article that replaces an article with two members and a
# footnote, a second article, the closing and an explanatory note.
_REGULATION = f"""<OfficielePublicatie {_TEXT}><Staatscourant>
<Bladaanduiding><Titelregel>Staatscourant</Titelregel></Bladaanduiding>
<BesluitKlassiek><RegelingKlassiek>
<RegelingOpschrift>
<Al>Regeling van de Minister tot wijziging van de Voorbeeldregeling</Al>
</RegelingOpschrift>
<Aanhef><Al>De Minister,</Al><Afkondiging><Al>Besluit:</Al></Afkondiging></Aanhef>
<Lichaam>
<WijzigArtikel><Kop><Label>Artikel</Label><Nummer>I</Nummer></Kop>
<Wat>De Voorbeeldregeling wordt als volgt gewijzigd:</Wat>
<RegelingMutatie><Vervang><Nummer>A</Nummer><Wat>Artikel 4.23a komt te luiden:</Wat>
<Artikel><Kop><Label>Artikel</Label><Nummer>4.23a</Nummer><Opschrift>Voorbeeld</Opschrift></Kop>
<Lid><LidNummer>1.</LidNummer><Inhoud>
<Al>Een <i>voorbeeld</i><Noot><NootNummer>1</NootNummer><Al>Stb. 2026, 1.</Al></Noot>
 is verplicht.</Al>
</Inhoud></Lid>
<Lid><LidNummer>2.</LidNummer><Inhoud><Lijst>
<Li><LiNummer>a.</LiNummer><Al>eerste;</Al></Li>
<Li><LiNummer>b.</LiNummer><Al>tweede.</Al></Li>
</Lijst></Inhoud></Lid>
</Artikel></Vervang></RegelingMutatie></WijzigArtikel>
<Artikel><Kop><Label>Artikel</Label><Nummer>II</Nummer></Kop>
<Inhoud><Al>Deze regeling treedt in werking met ingang van 1 januari 2027.</Al></Inhoud>
</Artikel>
</Lichaam>
<Sluiting><Slotformulering>
<Al>Deze regeling wordt in de Staatscourant geplaatst.</Al>
</Slotformulering></Sluiting>
</RegelingKlassiek>
<Toelichting><Kop><Opschrift>TOELICHTING</Opschrift></Kop>
<AlgemeneToelichting><Divisietekst><Kop><Nummer>1.</Nummer><Opschrift>Inleiding</Opschrift></Kop>
<Inhoud><Al>Deze regeling dient als voorbeeld.</Al></Inhoud></Divisietekst></AlgemeneToelichting>
</Toelichting></BesluitKlassiek></Staatscourant></OfficielePublicatie>"""


def stop_snapshot(
    nl_op: RegisteredSource, body: bytes, *, case: str = "stcrt_stop_kennisgeving"
) -> RawSnapshot:
    """`body` under the reference (and metadata record) of a STOP fixture, by default the
    notice."""
    fixture = golden(nl_op, case)
    return RawSnapshot.from_bytes(
        fixture.ref, body, source_url=fixture.source_url, retrieved_at=fixture.retrieved_at
    )


def test_a_stop_regulation_has_its_articles_between_the_preamble_and_the_closing(
    nl_op: RegisteredSource,
) -> None:
    raw = stop_snapshot(nl_op, _stop(_REGULATION))
    document = parse_publication(raw, schema_versions=(STOP_REGULATION,))
    assert [(p.path, p.number) for p in document.provisions] == [
        ("tekst-1", None),
        ("artikel-I", "I"),
        ("artikel-II", "II"),
        ("tekst-2", None),
    ]
    assert lines(document, "tekst-1") == [
        "Regeling van de Minister tot wijziging van de Voorbeeldregeling",
        "De Minister,",
        "Besluit:",
    ]
    amended = lines(document, "artikel-I")
    assert amended[0] == "De Voorbeeldregeling wordt als volgt gewijzigd:"
    assert "1. Een voorbeeld is verplicht." in amended  # the note leaves the running text
    # A member number goes before its first line, as in an officiele-publicatie file.
    assert "2. a. eerste;" in amended and "b. tweede." in amended
    assert amended[-1] == "noot 1: Stb. 2026, 1."
    assert "Staatscourant" not in amended  # the masthead (Bladaanduiding) is left out
    assert lines(document, "artikel-II") == [
        "Deze regeling treedt in werking met ingang van 1 januari 2027."
    ]
    assert lines(document, "tekst-2") == [
        "Deze regeling wordt in de Staatscourant geplaatst.",
        "TOELICHTING",
        "1. Inleiding",
        "Deze regeling dient als voorbeeld.",
    ]


# An invented BesluitCompact whose annex (WijzigBijlage) carries a regulation with
# articles, not free text: the shape of an amendment decision. The annex's articles 1 and
# 2 repeat the decision's own numbers; its article 3 does not.
_COMPACT_WITH_ARTICLES = f"""<OfficielePublicatie {_TEXT}><Staatscourant>
<Bladaanduiding><Titelregel>Staatscourant</Titelregel></Bladaanduiding>
<BesluitCompact>
<RegelingOpschrift><Al>Besluit tot vaststelling van de Voorbeeldregeling</Al></RegelingOpschrift>
<Aanhef><Al>De Minister,</Al><Al>Besluit:</Al></Aanhef>
<Lichaam>
<WijzigArtikel><Kop><Label>Artikel</Label><Nummer>1</Nummer></Kop>
<Wat>De Voorbeeldregeling wordt vastgesteld zoals in Bijlage A is opgenomen.</Wat>
</WijzigArtikel>
<Artikel><Kop><Label>Artikel</Label><Nummer>2</Nummer></Kop>
<Inhoud><Al>Dit besluit treedt in werking op 1 januari 2027.</Al></Inhoud></Artikel>
</Lichaam>
<Sluiting><Al>Aldus besloten,</Al></Sluiting>
<WijzigBijlage><Kop><Label>Bijlage</Label><Nummer>A</Nummer></Kop>
<RegelingCompact>
<RegelingOpschrift><Al>Voorbeeldregeling</Al></RegelingOpschrift>
<Lichaam>
<Artikel><Kop><Label>Artikel</Label><Nummer>1</Nummer><Opschrift>Begrippen</Opschrift></Kop>
<Inhoud><Al>In deze regeling wordt verstaan onder voorbeeld: een voorbeeld.</Al></Inhoud></Artikel>
<Artikel><Kop><Label>Artikel</Label><Nummer>2</Nummer></Kop>
<Inhoud><Al>Een voorbeeld is verplicht.</Al></Inhoud></Artikel>
<Artikel><Kop><Label>Artikel</Label><Nummer>3</Nummer></Kop>
<Inhoud><Al>Deze regeling wordt aangehaald als: Voorbeeldregeling.</Al></Inhoud></Artikel>
</Lichaam>
</RegelingCompact>
</WijzigBijlage>
<Motivering><Kop><Opschrift>Motivering</Opschrift></Kop>
<Divisie><Kop><Nummer>1.</Nummer><Opschrift>Inleiding</Opschrift></Kop>
<Divisietekst><Inhoud><Al>Dit besluit dient als voorbeeld.</Al></Inhoud></Divisietekst></Divisie>
</Motivering>
</BesluitCompact></Staatscourant></OfficielePublicatie>"""


def test_a_besluit_compact_annex_with_articles_makes_them_units_after_the_decisions_own(
    nl_op: RegisteredSource,
) -> None:
    """Only a free-text annex (`RegelingVrijetekst`) stays in the closing block. An annex
    that carries a regulation with articles splits the closing block: each of its
    articles is a unit between the decision's own articles and the motivation, keyed by
    position (`artikel@<n>`) where its number repeats one already taken."""
    raw = stop_snapshot(nl_op, _stop(_COMPACT_WITH_ARTICLES), case="stcrt_stop_compact")
    document = parse_publication(raw, schema_versions=(STOP_COMPACT,))
    assert [(p.path, p.number, p.heading) for p in document.provisions] == [
        ("tekst-1", None, None),
        ("artikel-1", "1", None),
        ("artikel-2", "2", None),
        ("tekst-2", None, None),
        ("artikel@3", "1", "Begrippen"),
        ("artikel@4", "2", None),
        ("artikel-3", "3", None),
        ("tekst-3", None, None),
    ]
    # A heading number without a title prefixes the next line, as everywhere.
    assert lines(document, "tekst-2") == ["Aldus besloten,", "Bijlage", "A Voorbeeldregeling"]
    assert lines(document, "artikel@4") == ["Een voorbeeld is verplicht."]
    assert lines(document, "tekst-3") == [
        "Motivering",
        "1. Inleiding",
        "Dit besluit dient als voorbeeld.",
    ]


@pytest.mark.parametrize(
    ("version", "name"),
    [
        ("9.9.9", "stop-uitlevering/9.9.9/BesluitKlassiek"),  # an unknown delivery version
        (None, "stop-uitlevering/<none>/BesluitKlassiek"),  # no schemaversie at all
    ],
)
def test_an_undeclared_or_missing_stop_version_is_drift_and_refused(
    nl_op: RegisteredSource, version: str | None, name: str
) -> None:
    raw = stop_snapshot(nl_op, _stop(_REGULATION, version=version))
    assert sniff(nl_op, raw) == name
    assert name not in nl_op.config.schema_versions
    with pytest.raises(ParseError, match=f"declares the schema '{name}'"):
        parse_publication(raw, schema_versions=nl_op.config.schema_versions)


@pytest.mark.parametrize(
    ("replacements", "name"),
    [
        # Another version of the text model under the same delivery version.
        (
            [(b'<Kennisgeving schemaversie="1.3.0">', b'<Kennisgeving schemaversie="9.9.9">')],
            "stop-uitlevering/1.2.0/Kennisgeving-9.9.9",
        ),
        # Another text model, with a version and without one. (An unversioned Kennisgeving
        # is declared since backfill run 20, W40, so an unknown model stands in for it.)
        (
            [(b"Kennisgeving", b"BesluitOnbekend")],
            "stop-uitlevering/1.2.0/BesluitOnbekend-1.3.0",
        ),
        (
            [(b' schemaversie="1.3.0"', b""), (b"Kennisgeving", b"MededelingOnbekend")],
            "stop-uitlevering/1.2.0/MededelingOnbekend",
        ),
    ],
)
def test_an_unknown_stop_text_model_is_drift_and_refused(
    nl_op: RegisteredSource, replacements: list[tuple[bytes, bytes]], name: str
) -> None:
    body = golden(nl_op, "stcrt_stop_kennisgeving").body
    for old, new in replacements:
        body = body.replace(old, new)
    raw = stop_snapshot(nl_op, body)
    assert sniff(nl_op, raw) == name
    assert name not in nl_op.config.schema_versions
    with pytest.raises(ParseError, match=f"declares the schema '{name}'"):
        parse_publication(raw, schema_versions=nl_op.config.schema_versions)


@pytest.mark.parametrize(
    ("new", "name"),
    [
        # A made-up text model in the shape of BesluitCompact.
        (b"BesluitOnbekend", "stop-uitlevering/1.2.0/BesluitOnbekend"),
        # A version on BesluitCompact other than the declared 1.3.0 (W40).
        (b'BesluitCompact schemaversie="9.9.9"', "stop-uitlevering/1.2.0/BesluitCompact-9.9.9"),
    ],
)
def test_a_text_model_beside_besluit_compact_is_still_drift_and_refused(
    nl_op: RegisteredSource, new: bytes, name: str
) -> None:
    compact = golden(nl_op, "stcrt_stop_compact")
    body = compact.body.replace(b"<BesluitCompact>", b"<" + new + b">", 1)
    body = body.replace(b"</BesluitCompact>", b"</" + new.split()[0] + b">", 1)
    raw = stop_snapshot(nl_op, body, case="stcrt_stop_compact")
    assert sniff(nl_op, raw) == name
    assert name not in nl_op.config.schema_versions
    with pytest.raises(ParseError, match=f"declares the schema '{name}'"):
        parse_publication(raw, schema_versions=nl_op.config.schema_versions)


def test_a_stop_delivery_without_a_text_is_drift_and_refused(nl_op: RegisteredSource) -> None:
    raw = stop_snapshot(nl_op, _stop(""))
    name = "stop-uitlevering/1.2.0/<none>"
    assert sniff(nl_op, raw) == name
    with pytest.raises(ParseError, match=f"declares the schema '{name}'"):
        parse_publication(raw, schema_versions=nl_op.config.schema_versions)
    with pytest.raises(ParseError, match="no text"):  # were that name ever declared
        parse_publication(raw, schema_versions=(name,))


def _with_action(action: str) -> bytes:
    return _stop(
        _REGULATION.replace("<Al>eerste;</Al>", f'<Al wijzigactie="{action}">eerste;</Al>')
    )


@pytest.mark.parametrize("action", ["verwijder", "vervang"])
def test_an_element_marked_for_anything_but_insertion_is_refused(
    nl_op: RegisteredSource, action: str
) -> None:
    """`wijzigactie="verwijder"` marks a removed element; read as text it would look
    current. Only `voegtoe` (an inserted element, whose text is current) is read."""
    raw = stop_snapshot(nl_op, _with_action(action))
    with pytest.raises(ParseError, match=f"wijzigactie=.?{action}"):
        parse_publication(raw, schema_versions=nl_op.config.schema_versions)


def test_an_element_marked_as_inserted_is_read_as_text(nl_op: RegisteredSource) -> None:
    raw = stop_snapshot(nl_op, _with_action("voegtoe"))
    document = parse_publication(raw, schema_versions=nl_op.config.schema_versions)
    assert "2. a. eerste;" in lines(document, "artikel-I")


@pytest.mark.parametrize("element", ["VerwijderdeTekst", "NieuweTekst"])
def test_renvooi_text_is_refused(nl_op: RegisteredSource, element: str) -> None:
    """An amendment in renvooi shows deleted and inserted words in place. Read as plain
    text, the deleted words would sit beside the new ones. Backfill run 20 brought ten
    real samples (W40); they stay refused until a unit reads renvooi."""
    marked = _REGULATION.replace(
        "<Al>eerste;</Al>", f"<Al>eerste <{element}>woord</{element}>;</Al>"
    )
    raw = stop_snapshot(nl_op, _stop(marked))
    with pytest.raises(ParseError, match=f"renvooi.*{element}"):
        parse_publication(raw, schema_versions=nl_op.config.schema_versions)

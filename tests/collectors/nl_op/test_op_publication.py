"""The publication parser: how each collection's XML maps to a work, an expression and
provisions, and what it refuses. The golden replay checks every value; these tests name
the rules (docs/sources/nl-op.md §5)."""

from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

import pytest

from lawc.collectors.base import DocRef, NormalizedDocument, ParseError, RawSnapshot
from lawc.collectors.nl_op.publication import declared_schema, parse_metadata, parse_publication

if TYPE_CHECKING:
    from tests.collectors.nl_op.conftest import Kit

VERSIONS = ("op-consolidated/op-consolidated_2014-05-15", "OP/2020-10-12")
RETRIEVED = datetime(2026, 12, 14, 16, 0, tzinfo=UTC)


def raw_for(
    kit: "type[Kit]", identifier: str, *, body: bytes | None = None, metadata: bool = True
) -> RawSnapshot:
    case, collection, group = kit.publications[identifier]
    hints: dict[str, object] = {"collection": collection, "group": group, "version": "1"}
    if metadata:
        hints["metadata"] = parse_metadata(kit.recorded(f"metadata-{identifier}.xml"))
    url = kit.xml_url(collection, group, identifier)
    ref = DocRef(
        native_id=identifier,
        url=url,
        expression_native_id=identifier,
        language="nl",
        hints=hints,
    )
    content = kit.fixture_raw(case) if body is None else body
    return RawSnapshot.from_bytes(ref, content, source_url=url, retrieved_at=RETRIEVED)


def parse(kit: "type[Kit]", identifier: str, **kwargs: object) -> NormalizedDocument:
    return parse_publication(raw_for(kit, identifier, **kwargs), schema_versions=VERSIONS)  # type: ignore[arg-type]


def texts(document: NormalizedDocument) -> dict[str, str]:
    return {p.path: p.text for p in document.provisions}


# --- metadata ----------------------------------------------------------------------------- #


def test_the_metadata_record_keeps_every_entry_in_order(kit: "type[Kit]") -> None:
    record = parse_metadata(kit.recorded("metadata-kst-21501-02-3517.xml"))
    assert record[0] == ["OVERHEIDop.documentStatus", "", "Opgemaakt na onopgemaakt"]
    assert ["OVERHEIDop.dossiernummer", "", "21501-02"] in record
    assert ["DC.type", "OVERHEIDop.KamerstukTypen", "Motie"] in record
    assert ["DC.type", "OVERHEIDop.Parlementair", "Kamerstuk"] in record
    assert len(record) == 22


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (b"<metadata_gegevens><metadata name='DC.title'/></metadata_gegevens>", "content"),
        (b"<officiele-publicatie/>", "not a metadata"),
        (b"<!DOCTYPE x><metadata_gegevens/>", "DOCTYPE"),
    ],
)
def test_an_unreadable_metadata_record_is_a_parse_error(body: bytes, message: str) -> None:
    with pytest.raises(ParseError, match=message):
        parse_metadata(body)


# --- work and expression --------------------------------------------------------------- #


def test_a_kamerstuk_is_one_work_with_one_expression_keyed_on_its_identifier(
    kit: "type[Kit]",
) -> None:
    document = parse(kit, "kst-21501-02-3517")
    work, expression = document.work, document.expression
    assert (work.jurisdiction, work.native_id, work.type) == (
        "NL",
        "kst-21501-02-3517",
        "kamerstuk",
    )
    assert [(a.scheme, a.value) for a in work.aliases] == [
        ("op", "kst-21501-02-3517"),
        ("kamerstuk", "21501-02-3517"),
    ]
    assert work.metadata["dossier"] == "21501-02"
    assert work.metadata["dossier_title"] == "Raad Algemene Zaken en Raad Buitenlandse Zaken"
    assert work.metadata["document_types"] == {
        "OVERHEIDop.KamerstukTypen": "Motie",
        "OVERHEIDop.Parlementair": "Kamerstuk",
    }
    assert expression.native_id == "kst-21501-02-3517"
    assert expression.title is not None and expression.title.startswith("Raad Algemene Zaken")
    assert expression.published_on == date(2026, 12, 11)  # DCTERMS.available
    assert expression.valid_from == date(2026, 12, 11)
    assert expression.valid_to is None
    assert expression.metadata["issued"] == "2026-12-10"
    assert expression.metadata["document_status"] == "Opgemaakt na onopgemaakt"
    assert expression.gazette_ref == "kst-21501-02-3517"
    assert (expression.source_declared, expression.authoritative) == (False, False)
    assert (
        expression.authentic_url == "https://zoek.officielebekendmakingen.nl/kst-21501-02-3517.html"
    )
    assert expression.schema_version == "op-consolidated/op-consolidated_2014-05-15"
    assert expression.language == "nl"
    assert expression.source_format == "op-xml"


@pytest.mark.parametrize(
    ("identifier", "authoritative"),
    [
        # The gazettes: since 1 July 2009 their electronic edition is the authentic one.
        ("stb-2026-454", True),
        ("stcrt-2026-24909-n1", True),
        ("trb-2026-134", True),
        # The parliamentary papers: an official record, but they promulgate nothing.
        ("kst-21501-02-3517", False),
        ("h-tk-20262027-13-1", False),
        ("ah-tk-20262027-621", False),
        ("kv-tk-2026Z27218", False),
    ],
)
def test_the_gazettes_are_authoritative_and_the_parliamentary_papers_are_not(
    kit: "type[Kit]", identifier: str, authoritative: bool
) -> None:
    """docs/sources/nl-op.md §5: `authoritative` means legal force (docs/api.md §6)."""
    assert parse(kit, identifier).expression.authoritative is authoritative


def test_shared_numbers_are_metadata_not_aliases(kit: "type[Kit]") -> None:
    answer = parse(kit, "ah-tk-20262027-621").work
    assert [(a.scheme, a.value) for a in answer.aliases] == [("op", "ah-tk-20262027-621")]
    assert answer.metadata["vraagnummer"] == "2026Z22540"  # also on the question kv-tk-2026Z22540
    treaty = parse(kit, "trb-2026-134").work
    assert treaty.metadata["verdragnummer"] == "002081"
    rectification = parse(kit, "stcrt-2026-24909-n1").work
    assert rectification.metadata["requires"] == "stcrt-2026-24909"


def test_a_publication_without_issued_date_uses_available(kit: "type[Kit]") -> None:
    expression = parse(kit, "stcrt-2026-24909-n1").expression
    assert expression.published_on == expression.valid_from == date(2026, 12, 14)
    assert "issued" not in expression.metadata


def test_each_collection_gives_its_work_type(kit: "type[Kit]") -> None:
    types = {identifier: parse(kit, identifier).work.type for identifier in kit.publications}
    assert types == {
        "stb-2026-454": "staatsblad",
        "stcrt-2026-24909-n1": "staatscourant",
        "trb-2026-134": "tractatenblad",
        "kst-21501-02-3517": "kamerstuk",
        "h-tk-20262027-13-1": "handelingen",
        "ah-tk-20262027-621": "aanhangsel",
        "kv-tk-2026Z27218": "kamervragen",
    }


# --- provisions -------------------------------------------------------------------------- #


def test_a_decree_has_its_article_between_the_preamble_and_the_closing(kit: "type[Kit]") -> None:
    document = parse(kit, "stb-2026-454")
    assert [p.path for p in document.provisions] == ["tekst-1", "artikel@1", "tekst-2"]
    article = document.provisions[1]
    assert (article.number, article.heading) == (None, "Enig artikel")
    assert article.text.startswith("Het besluit van 4 november 2026")
    assert article.text.endswith("treedt in werking met ingang van 1 januari 2027.")
    preamble, closing = document.provisions[0].text, document.provisions[2].text
    assert preamble.startswith("Besluit van 7 december 2026 tot vaststelling")
    assert "Wij Willem-Alexander" in preamble
    assert "E. Boekholt-O\u2019Sullivan" in closing  # names are not split or run together
    assert "NOTA VAN TOELICHTING" in closing


def test_questions_and_answers_are_provisions_in_order(kit: "type[Kit]") -> None:
    document = parse(kit, "ah-tk-20262027-621")
    paths = [p.path for p in document.provisions]
    assert paths[0] == "tekst-1"
    assert paths[1:5] == ["vraag-1", "antwoord-1", "vraag-2", "antwoord-2"]
    assert len(paths) == 1 + 7 * 2
    first = document.provisions[1]
    assert (first.number, first.heading) == ("1", None)
    assert "Vraag 1" not in first.text
    # A footnote leaves the running text and follows it.
    assert first.text.endswith(
        "noot 1: Al Jazeera, «Israel to restart land registration in West Bank. What that "
        "means», 16 februari 2026, https://edition.cnn.com/2026/02/15/middleeast/israel-advances-"
        "registration-of-west-bank-territory-as-state-land-intl-latam."
    )
    assert "?1" not in first.text and "Area C vastlegt?\nnoot 1" in first.text


def test_written_questions_have_one_provision_per_question(kit: "type[Kit]") -> None:
    document = parse(kit, "kv-tk-2026Z27218")
    assert [p.path for p in document.provisions] == ["tekst-1"] + [
        f"vraag-{n}" for n in range(1, 15)
    ]
    intro = document.provisions[0].text
    assert "Vragen van de leden Mutluer, Westerveld en De Hoop (allen PRO)" in intro


def test_a_treaty_notice_is_split_in_its_lettered_sections(kit: "type[Kit]") -> None:
    document = parse(kit, "trb-2026-134")
    assert [(p.path, p.number, p.heading) for p in document.provisions] == [
        ("tekst-1", None, None),
        ("divisie-A", "A", "TITEL"),
        ("divisie-G", "G", "INWERKINGTREDING"),
        ("tekst-2", None, None),
    ]
    assert "002081 en 013113" in document.provisions[1].text


def test_a_notice_without_units_is_one_block_with_table_rows_and_list_items(
    kit: "type[Kit]",
) -> None:
    document = parse(kit, "stcrt-2026-24909-n1")
    [block] = document.provisions
    assert block.path == "tekst-1"
    lines = block.text.split("\n")
    assert lines[0].startswith("Publicatie Rijksdienst voor Ondernemend Nederland")
    assert "| C/2026/90077 | 5.11.2026" in lines  # behind its empty first cell (W87)
    assert "□ De wijziging heeft gevolgen voor het enig document.”" in lines
    assert "“Titel" in lines


def test_a_motion_is_one_block(kit: "type[Kit]") -> None:
    [block] = parse(kit, "kst-21501-02-3517").provisions
    assert block.path == "tekst-1"
    assert "MOTIE VAN DE LEDEN PIRI EN VAN BAARLE" in block.text
    assert "21 501-02" in block.text


def test_a_handelingen_item_has_its_speaker_turns(kit: "type[Kit]") -> None:
    document = parse(kit, "h-tk-20262027-13-1")
    assert document.expression.schema_version == "OP/2020-10-12"
    assert [p.path for p in document.provisions] == ["tekst-1", "spreekbeurt@1"]
    turn = document.provisions[1].text
    assert turn.startswith("De heer Thom Campen van VVD")
    assert "Ik open de vergadering van 13 oktober 2026." in turn


def test_no_fixture_has_a_blank_provision(kit: "type[Kit]") -> None:
    for identifier in kit.publications:
        for provision in parse(kit, identifier).provisions:
            assert provision.text.strip(), (identifier, provision.path)


def test_a_unit_with_a_heading_and_no_text_keeps_its_heading_as_text(kit: "type[Kit]") -> None:
    decree = kit.fixture_raw("stb_decree")
    start = decree.index(b"<artikel status")
    end = decree.index(b"</artikel>") + len(b"</artikel>")
    repealed = (
        b"<artikel><kop><label>Artikel</label><nr>1</nr><titel>Vervallen</titel></kop></artikel>"
    )
    vervallen = parse(
        kit, "stb-2026-454", body=decree[:start] + repealed + decree[end:]
    ).provisions[1]
    assert (vervallen.path, vervallen.number, vervallen.heading, vervallen.text) == (
        "artikel-1",
        "1",
        None,
        "Vervallen",
    )


# --- refusals ------------------------------------------------------------------------------ #


def test_an_undeclared_schema_is_refused(kit: "type[Kit]") -> None:
    with pytest.raises(ParseError, match="op-consolidated_2099-01-01"):
        parse(kit, "stb-2026-454", body=kit.fixture_raw("unknown_schema"))


def test_a_reference_without_metadata_is_refused(kit: "type[Kit]") -> None:
    with pytest.raises(ParseError, match="metadata"):
        parse(kit, "stb-2026-454", metadata=False)


def test_metadata_of_another_publication_is_refused(kit: "type[Kit]") -> None:
    raw = raw_for(kit, "stb-2026-454")
    other = parse_metadata(kit.recorded("metadata-trb-2026-134.xml"))
    ref = raw.ref.model_copy(update={"hints": {**raw.ref.hints, "metadata": other}})
    moved = RawSnapshot.from_bytes(ref, raw.body, source_url=raw.source_url, retrieved_at=RETRIEVED)
    with pytest.raises(ParseError, match="trb-2026-134"):
        parse_publication(moved, schema_versions=VERSIONS)


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (b'<?xml version="1.0"?><events dag="2026-12-14"/>', "officiele-publicatie"),
        (b"<!DOCTYPE html><html><body>Even geduld</body></html>", "DOCTYPE"),
        (
            b'<officiele-publicatie xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
            b'xsi:noNamespaceSchemaLocation="https://repository.officiele-overheidspublicaties.nl/'
            b'Schema/OP/2020-10-12/xsd/OP.xsd"><metadata/></officiele-publicatie>',
            "no body",
        ),
        (
            b'<officiele-publicatie xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
            b'xsi:noNamespaceSchemaLocation="https://repository.officiele-overheidspublicaties.nl/'
            b'Schema/OP/2020-10-12/xsd/OP.xsd"><kamerstuk><stuk>  </stuk></kamerstuk>'
            b"</officiele-publicatie>",
            "no text",
        ),
    ],
)
def test_files_that_are_not_publications_are_refused(
    kit: "type[Kit]", body: bytes, message: str
) -> None:
    with pytest.raises(ParseError, match=message):
        parse(kit, "kst-21501-02-3517", body=body)


def test_the_declared_schema_is_read_from_the_first_bytes(kit: "type[Kit]") -> None:
    assert declared_schema(kit.fixture_raw("kst_motion")) == VERSIONS[0]
    assert declared_schema(kit.fixture_raw("h_tk_opening")) == VERSIONS[1]
    assert declared_schema(kit.fixture_raw("unknown_schema")) == (
        "op-consolidated/op-consolidated_2099-01-01"
    )
    assert declared_schema(b"<officiele-publicatie/>") is None


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"metadata": [["DC.identifier", "", "stb-2026-454"], ["DC.title", ""]]}, "metadata"),
        ({"metadata": "DC.identifier=stb-2026-454"}, "metadata"),
        ({"collection": "gmb"}, "not one nl_op collects"),
    ],
)
def test_a_reference_with_unusable_hints_is_refused(
    kit: "type[Kit]", change: dict[str, object], message: str
) -> None:
    raw = raw_for(kit, "stb-2026-454")
    ref = raw.ref.model_copy(update={"hints": {**raw.ref.hints, **change}})
    moved = RawSnapshot.from_bytes(ref, raw.body, source_url=raw.source_url, retrieved_at=RETRIEVED)
    with pytest.raises(ParseError, match=message):
        parse_publication(moved, schema_versions=VERSIONS)


@pytest.mark.parametrize(
    ("dates", "message"),
    [([], "no publication date"), ([["DCTERMS.available", "", "11 december 2026"]], "unreadable")],
)
def test_a_record_without_a_readable_publication_date_is_refused(
    kit: "type[Kit]", dates: list[list[str]], message: str
) -> None:
    raw = raw_for(kit, "stb-2026-454")
    record = parse_metadata(kit.recorded("metadata-stb-2026-454.xml"))
    kept = [e for e in record if e[0] not in ("DCTERMS.available", "DCTERMS.issued")] + dates
    ref = raw.ref.model_copy(update={"hints": {**raw.ref.hints, "metadata": kept}})
    moved = RawSnapshot.from_bytes(ref, raw.body, source_url=raw.source_url, retrieved_at=RETRIEVED)
    with pytest.raises(ParseError, match=message):
        parse_publication(moved, schema_versions=VERSIONS)

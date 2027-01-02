"""W87: a publication that shows a change in place keeps the old and the new words, between
signs: `Richtlijn [-79-]{+2009+}` (the owner's choice of 2 January 2027)."""

import time

import pytest

from lawc.collectors.base import NormalizedDocument, ParseError, RawSnapshot
from lawc.collectors.nl_op import marks
from lawc.collectors.nl_op.publication import parse_publication
from lawc.collectors.registry import RegisteredSource
from lawc.runs.replay import fixtures_of

_TEXT = 'xmlns="https://standaarden.overheid.nl/stop/imop/tekst/"'
# The invented ministerial regulation of test_op_staatscourant_formats.py.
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
FIRST = "<Al>eerste;</Al>"
ARTICLE = "<Artikel><Kop><Label>Artikel</Label><Nummer>II</Nummer></Kop>"


def golden(nl_op: RegisteredSource, case: str) -> RawSnapshot:
    [fixture] = [f for f in fixtures_of(nl_op) if f.name == case]
    return fixture.raw_snapshot()


def read(nl_op: RegisteredSource, old: str, new: str) -> NormalizedDocument:
    """The invented regulation with one piece of its XML replaced."""
    assert _REGULATION.count(old) == 1
    notice = golden(nl_op, "stcrt_stop_kennisgeving")
    body = (
        '<OfficielePublicatie schemaversie="1.2.0" '
        'xmlns="https://standaarden.overheid.nl/lvbb/stop/uitlevering/">'
        f"{_REGULATION.replace(old, new)}</OfficielePublicatie>"
    )
    raw = RawSnapshot.from_bytes(
        notice.ref, body.encode(), source_url=notice.source_url, retrieved_at=notice.retrieved_at
    )
    return parse_publication(raw, schema_versions=nl_op.config.schema_versions)


def lines(document: NormalizedDocument, path: str) -> list[str]:
    [provision] = [p for p in document.provisions if p.path == path]
    return provision.text.split("\n")


def test_a_real_regulation_keeps_its_old_and_its_new_words(nl_op: RegisteredSource) -> None:
    raw = golden(nl_op, "stcrt_stop_marked")
    document = parse_publication(raw, schema_versions=nl_op.config.schema_versions)
    assert document.expression.metadata["marked_changes"] is True
    text = "\n".join(lines(document, "artikel-I"))
    assert "Standaard aanvragen en meldingen, versie [-4.0-]{+5.0+}." in text
    assert text.count("[-Deze bijlage wordt") == text.count("{+Deze bijlage wordt") == 2
    assert (text.count("[-"), text.count("{+")) == (text.count("-]"), text.count("+}")) == (3, 3)


@pytest.mark.parametrize(
    ("new", "line"),
    [
        ("<Al>een <VerwijderdeTekst>oud</VerwijderdeTekst><NieuweTekst>nieuw</NieuweTekst> "
         "woord;</Al>", "a. een [-oud-]{+nieuw+} woord;"),
        # The space belongs to neither: no sign stands beside one.
        ("<Al>een<NieuweTekst> nieuw </NieuweTekst>woord;</Al>", "a. een {+nieuw+} woord;"),
        ("<Al>een<VerwijderdeTekst> </VerwijderdeTekst> woord;</Al>", "a. een woord;"),
        ('<Al wijzigactie="verwijder">eerste;</Al>', "a. [-eerste;-]"),
        ('<Al wijzigactie="voegtoe">eerste;</Al>', "a. {+eerste;+}"),
        # Only the frame around the text is new or removed.
        ('<Al wijzigactie="nieuweContainer">eerste;</Al>', "2. a. eerste;"),
        ('<Al wijzigactie="verwijderContainer">eerste;</Al>', "2. a. eerste;"),
        # The innermost mark counts, and pairs never nest.
        ('<Al wijzigactie="voegtoe">nieuw <VerwijderdeTekst>oud</VerwijderdeTekst> nieuw</Al>',
         "a. {+nieuw+} [-oud-] {+nieuw+}"),
        ('<Al wijzigactie="verwijder">een <VerwijderdeTekst>oud</VerwijderdeTekst> woord</Al>',
         "a. [-een oud woord-]"),
    ],
)  # fmt: skip
def test_signs_stand_around_removed_and_new_words(
    nl_op: RegisteredSource, new: str, line: str
) -> None:
    [found] = [text for text in lines(read(nl_op, FIRST, new), "artikel-I") if "a. " in text]
    assert found.endswith(line)


def test_one_pair_holds_an_items_number_and_the_lines_that_follow(
    nl_op: RegisteredSource,
) -> None:
    item = "<Li><LiNummer>a.</LiNummer><Al>eerste;</Al></Li>"
    new = (
        '<Li wijzigactie="verwijder"><LiNummer>a.</LiNummer><Al>oud;</Al></Li>'
        '<Li wijzigactie="voegtoe"><LiNummer>a.</LiNummer><Al>een;</Al></Li>'
        '<Li wijzigactie="voegtoe"><LiNummer>aa.</LiNummer><Al>twee;</Al></Li>'
    )
    text = "\n".join(lines(read(nl_op, item, new), "artikel-I"))
    assert "2. [-a. oud;-]\n{+a. een;\naa. twee;+}\nb. tweede." in text


def test_a_marked_row_has_one_pair_and_a_marked_word_stays_in_its_cell(
    nl_op: RegisteredSource,
) -> None:
    table = (
        '<table><tgroup cols="3"><colspec colname="a"/><colspec colname="b"/>'
        '<colspec colname="c"/><tbody>'
        '<row wijzigactie="verwijder"><entry colname="a"><Al>A050</Al></entry>'
        '<entry colname="b"/><entry colname="c"><Al>Smient</Al></entry></row>'
        '<row><entry colname="a"/><entry colname="b"><Al><NieuweTekst>1,7</NieuweTekst></Al>'
        '</entry><entry colname="c"><Al>-12,1</Al></entry></row>'
        "</tbody></tgroup></table>"
    )
    text = lines(read(nl_op, FIRST, FIRST + table), "artikel-I")
    assert "[-A050 | | Smient-]" in text
    assert "| {+1,7+} | -12,1" in text


def test_a_marked_footnote_keeps_its_signs(nl_op: RegisteredSource) -> None:
    document = read(nl_op, "<Al>Stb. 2026, 1.</Al>", "<Al><NieuweTekst>Stb.</NieuweTekst> 1.</Al>")
    assert lines(document, "artikel-I")[-1] == "noot 1: {+Stb.+} 1."


def test_a_changed_article_number_shows_both_and_its_path_is_the_new_one(
    nl_op: RegisteredSource,
) -> None:
    number = "<VerwijderdeTekst>II</VerwijderdeTekst><NieuweTekst>III</NieuweTekst></Nummer></Kop>"
    document = read(nl_op, ARTICLE, ARTICLE.replace("II</Nummer></Kop>", number))
    [article] = [p for p in document.provisions if p.path == "artikel-III"]
    assert article.number == "[-II-]{+III+}"


def test_a_removed_article_leaves_its_number_to_the_article_that_has_it_now(
    nl_op: RegisteredSource,
) -> None:
    removed = (
        '<Artikel wijzigactie="verwijder"><Kop><Label>Artikel</Label><Nummer>II</Nummer>'
        "<Opschrift>Oud</Opschrift></Kop><Inhoud><Al>Vervallen tekst.</Al></Inhoud></Artikel>"
    )
    document = read(nl_op, ARTICLE, removed + ARTICLE)
    found = {p.path: (p.number, p.heading, p.text) for p in document.provisions}
    assert found["artikel@2"] == ("[-II-]", "[-Oud-]", "[-Vervallen tekst.-]")
    assert found["artikel-II"][0] == "II"


@pytest.mark.parametrize(
    ("element", "opening", "closing"), [("Verwijder", "[-", "-]"), ("VoegToe", "{+", "+}")]
)
def test_a_section_that_goes_or_comes_as_a_whole_has_signs_but_for_its_introduction(
    nl_op: RegisteredSource, element: str, opening: str, closing: str
) -> None:
    """The official print crosses out or underlines all of it (stcrt-2025-21885, items H and K).
    Nothing inside such a section has a mark of its own."""
    xml = _REGULATION.replace("<Vervang>", f"<{element}>").replace("</Vervang>", f"</{element}>")
    document = read(nl_op, _REGULATION, xml)
    before, _, after = "\n".join(lines(document, "artikel-I")).partition(opening)
    section, _, rest = after.partition(closing)
    assert before.endswith("Artikel 4.23a komt te luiden:\n")
    assert "voorbeeld is verplicht." in section
    assert "b. tweede." in section
    assert rest.strip() == f"noot {opening}1: Stb. 2026, 1.{closing}"
    assert document.expression.metadata["marked_changes"] is True
    assert all(opening not in p.text for p in document.provisions if p.path != "artikel-I")


def test_a_publication_without_marks_has_no_signs_and_says_nothing(
    nl_op: RegisteredSource,
) -> None:
    """Its own characters stay as they are, signs or not."""
    document = read(nl_op, FIRST, "<Al>tussen [-2% en -7%] {+x+};</Al>")
    assert "2. a. tussen [-2% en -7%] {+x+};" in lines(document, "artikel-I")
    assert "marked_changes" not in document.expression.metadata


@pytest.mark.parametrize("own", ["[-2%", "7-]", "{+", "+}", marks.REMOVED, marks.NEW, marks.PLAIN])
def test_marks_beside_a_sign_of_the_publishers_own_are_refused(
    nl_op: RegisteredSource, own: str
) -> None:
    with pytest.raises(ParseError, match=r"its own text has a sign that we use for that: .*tussen"):
        read(nl_op, FIRST, f"<Al>tussen {own} <NieuweTekst>nieuw</NieuweTekst>;</Al>")


def test_a_sign_that_forms_when_an_invisible_character_goes_is_refused(
    nl_op: RegisteredSource,
) -> None:
    """Publishing drops soft hyphens, so the two characters stand beside each other there."""
    with pytest.raises(ParseError, match="its own text has a sign"):
        read(nl_op, FIRST, "<Al>tussen [\u00ad-2% <NieuweTekst>nieuw</NieuweTekst>;</Al>")


@pytest.mark.parametrize(
    ("new", "line"),
    [
        ("[<VerwijderdeTekst>-</VerwijderdeTekst><NieuweTekst>5</NieuweTekst>]", "[[---]{+5+}]"),
        ("[a<VerwijderdeTekst>-</VerwijderdeTekst>]", "[a[---]]"),
    ],
)
def test_brackets_beside_a_changed_dash_are_no_sign(
    nl_op: RegisteredSource, new: str, line: str
) -> None:
    [found] = [x for x in lines(read(nl_op, FIRST, f"<Al>{new}</Al>"), "artikel-I") if "a. " in x]
    assert found.endswith(line)


def test_a_formula_with_a_cells_separator_is_read(nl_op: RegisteredSource) -> None:
    new = "<Al><NieuweTekst>x &lt; |(c - v)/v|</NieuweTekst> en | y</Al>"
    [found] = [x for x in lines(read(nl_op, FIRST, new), "artikel-I") if "a. " in x]
    assert found.endswith("a. {+x < |(c - v)/v|+} en | y")


def test_a_removed_invisible_character_gives_no_empty_pair(nl_op: RegisteredSource) -> None:
    new = "<Al>eer<VerwijderdeTekst>\u200b</VerwijderdeTekst>ste <NieuweTekst>x</NieuweTekst></Al>"
    [found] = [x for x in lines(read(nl_op, FIRST, new), "artikel-I") if "a. " in x]
    assert found.endswith("a. eerste {+x+}")


def test_an_unknown_action_is_refused(nl_op: RegisteredSource) -> None:
    with pytest.raises(ParseError, match="<Al wijzigactie='vervang'> is not known"):
        read(nl_op, FIRST, '<Al wijzigactie="vervang">eerste;</Al>')


def test_new_words_inside_removed_text_are_refused(nl_op: RegisteredSource) -> None:
    with pytest.raises(ParseError, match="<NieuweTekst> marks new text inside removed text"):
        read(nl_op, FIRST, '<Al wijzigactie="verwijder">a <NieuweTekst>b</NieuweTekst></Al>')


def test_a_new_section_inside_removed_text_is_refused(nl_op: RegisteredSource) -> None:
    xml = _REGULATION.replace("<Vervang>", "<VoegToe>").replace("</Vervang>", "</VoegToe>")
    xml = xml.replace("<RegelingMutatie>", '<RegelingMutatie wijzigactie="verwijder">')
    with pytest.raises(ParseError, match="<VoegToe> marks new text inside removed text"):
        read(nl_op, _REGULATION, xml)


def test_the_check_takes_a_time_that_grows_with_the_text() -> None:
    """One provision has 746,000 letters. Here a run is joined once, not once for each word."""

    def seconds(words: int) -> float:
        text = marks.PLAIN + "a € " * words
        began = time.process_time()
        marks.written(text)
        return time.process_time() - began

    seconds(1_000)
    assert seconds(200_000) < 40 * max(seconds(20_000), 0.005)  # ten times as long: 100 times

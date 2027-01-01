"""The XHTML reader on a consolidation-shaped page: units, headings, tables, markers.

The recorded XHTML fixture is a short OJ C notice with no articles; this page has the
shape of CELLAR's consolidated XHTML (an `eli-container` with `art_N` and `anx_N`
subdivisions, a reference line, a disclaimer and amendment markers).
"""

import time
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from lawc.collectors.base import ParseError, WebPageError
from lawc.collectors.eu_cellar import _xml, xhtml
from lawc.collectors.eu_cellar.xhtml import read_xhtml

RECORDED = Path(__file__).resolve().parent / "recorded"

PAGE = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML//EN" "xhtml-strict.dtd">
<html xmlns="http://www.w3.org/1999/xhtml"><head><title>02099R0001</title></head>
<body>
<p class="disclaimer">This text is meant purely as a documentation tool and has no legal effect.</p>
<p class="reference">02099R0001 — EN — 01.01.2100 — 001.001 — 1</p>
<div class="eli-container">
 <div class="eli-main-title"><p class="title-doc-first">Regulation (EU) 2099/1</p></div>
 <p class="arrow">&#9658;B</p>
 <p class="normal">THE COMMISSION, Having regard to the Treaty,</p>
 <div class="eli-subdivision" id="cpt_I"><p class="title-division-1">CHAPTER I</p>
  <div class="eli-subdivision" id="art_1">
   <p class="title-article-norm">Article 1</p>
   <div class="eli-title"><p class="stitle-article-norm">Subject matter</p></div>
   <div class="norm"><span class="no-parag">1.  </span><div class="norm inline-element">This
    Regulation <span class="modref">&#9658;M1</span>lays down rules&#9668;.</div></div>
   <table><tr><td><p>(a)</p></td><td><p>the rule</p></td><td/></tr></table>
  </div>
  <div class="eli-subdivision" id="art_1.par_1"><p>not a unit: a paragraph id</p></div>
 </div>
 <div class="eli-subdivision" id="anx_II"><p class="title-annex-1">ANNEX II</p><p>Values</p></div>
 <hr/>
 <p class="final">Done at Brussels.</p>
</div>
</body></html>"""


def test_a_consolidated_page_gives_units_heading_and_text_without_furniture() -> None:
    text = read_xhtml(PAGE.encode())
    assert text.language == "EN"
    assert text.title == "Regulation (EU) 2099/1"
    provisions = {p.path: p for p in text.units.provisions()}
    assert list(provisions) == ["txt", "art_1", "anx_II"]
    article = provisions["art_1"]
    assert article.heading == "Subject matter"
    assert article.text == "1. This Regulation lays down rules.\n(a) | the rule"
    assert "CHAPTER I" in provisions["txt"].text
    assert "not a unit: a paragraph id" in provisions["txt"].text
    assert "Done at Brussels." in provisions["txt"].text
    assert "documentation tool" not in provisions["txt"].text
    assert "►" not in provisions["txt"].text
    assert provisions["anx_II"].text == "ANNEX II\nValues"


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (b"<?xml version='1.0'?><feed/>", "not XHTML"),
        (b'<html xmlns="http://www.w3.org/1999/xhtml"><head/></html>', "no body"),
    ],
)
def test_a_page_that_is_not_xhtml_is_refused(body: bytes, message: str) -> None:
    with pytest.raises(ParseError, match=message):
        read_xhtml(body)


# --- a page of several documents (W47) ------------------------------------------------- #

PARTS = """<html xmlns="http://www.w3.org/1999/xhtml"><head><title>L</title></head><body>
<table><tr><td><p class="oj-hd-date">1.1.2099</p></td><td><p class="oj-hd-lg">{languages}</p></td>
<td><p class="oj-hd-ti">Official Journal of the European Union</p></td></tr></table>
<div class="eli-container">
 <div class="eli-main-title"><p class="oj-doc-ti">Council Decision 2099/1</p></div>
 <div class="eli-subdivision" id="art_1"><p class="oj-ti-art">Article 1</p><p>Approved.</p></div>
</div>
<hr class="oj-doc-sep"/>
<div><div class="eli-container" id="anx_I">
 <p class="oj-doc-ti">ANNEX I</p><p class="oj-doc-ti">Framework Convention</p>
 <div class="eli-subdivision" id="anx_I"><div class="eli-subdivision" id="art_1">
  <p class="oj-ti-art">Article 1</p><p>Use of terms.</p></div></div>
 <table><tr><td><p>A</p></td><td><p>12</p></td></tr></table>
</div></div>
<div><div class="eli-container">
  <div class="eli-main-title"><p>PROTOCOL on trade</p></div><p>The Parties agree.</p>
 </div>
 <div><div class="eli-container" id="agr_1.anx_II">
  <p class="oj-doc-ti">ANNEX II</p><p>Tariffs.</p></div></div>
</div>
<div class="eli-container"><p>A declaration.</p></div>
</body></html>"""


def test_every_part_of_a_page_is_read_in_order() -> None:
    text = read_xhtml(PARTS.format(languages="EN").encode())
    assert text.title == "Council Decision 2099/1"
    provisions = {p.path: p for p in text.units.provisions()}
    # An annex keeps its number; any other later part is a `doc`, by its place on the page.
    assert list(provisions) == ["txt", "art_1", "anx_I", "doc_2", "anx_II", "doc_4"]
    assert provisions["art_1"].text == "Approved."
    assert provisions["anx_I"].heading == "ANNEX I Framework Convention"
    assert provisions["anx_I"].text == "Article 1\nUse of terms.\nA | 12"
    assert provisions["doc_2"].heading == "PROTOCOL on trade"
    assert provisions["doc_2"].text == "The Parties agree."
    assert provisions["anx_II"].text == "Tariffs."
    assert (provisions["doc_4"].heading, provisions["doc_4"].text) == (None, "A declaration.")


def _page(*parts: str) -> bytes:
    act = '<div class="eli-container"><p>Decision.</p></div>'
    return (
        '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
        + act
        + "".join(parts)
        + "</body></html>"
    ).encode()


def _part(title: str, id_: str = "", css: str = "oj-doc-ti") -> str:
    identity = f' id="{id_}"' if id_ else ""
    return f'<div class="eli-container"{identity}><p class="{css}">{title}</p><p>Text.</p></div>'


@pytest.mark.parametrize(
    ("part", "path"),
    [
        (_part("ANNEX II"), "anx_II"),
        (_part("ANNEXE 3"), "anx_3"),
        (_part("ANHANG IV"), "anx_IV"),
        (_part("BIJLAGE B"), "anx_B"),
        (_part("Annex V to the Agreement"), "anx_V"),
        (_part("ANNEX", "agr_1.anx_1"), "anx_1"),
        (_part("LIST OF GOODS", "anx_VI"), "anx_VI"),
        (_part("LIST OF GOODS", "agr_1.anx_\u00a0VII"), "anx_VII"),
        (_part("ANNEX II(a) (SAA Annex II(a)) TARIFFS"), "anx_IIa"),
        (_part("ANHANG IIa ZOLL"), "anx_IIa"),
        (_part("BIJLAGE II a) (SAO Bijlage II a))"), "anx_IIa"),
        (_part("ANNEXE II A) CONCESSIONS"), "anx_IIa"),
        (_part("ANNEX 3 a list of goods"), "anx_3"),
        (_part("ANNEX III A"), "anx_IIIA"),
        (_part("ANHANG V B des Protokolls II"), "anx_VB"),
        (_part("BIJLAGE IV f"), "anx_IVf"),
        (_part("ANNEXE I-B"), "anx_I-B"),
        (_part("BIJLAGE 7-A-1"), "anx_7-A-1"),
        (_part("ANNEX 2 - LIST"), "anx_2"),
        (_part("ANNEXE III A LA DÉCISION"), "anx_III"),
        (_part("ANNEXE A L'ACCORD"), "doc_1"),
        (_part("ANNEXE A ÉLIMINATION"), "anx_A"),
        (_part("BIJLAGE De lijst"), "doc_1"),
        (_part("ANNEX In accordance with Article 2"), "doc_1"),
        (_part("ANNEXE N° 3"), "anx_3"),
        (_part("BIJLAGEN", "agr_1.anx_N"), "doc_1"),
        (_part("ANNEX"), "doc_1"),  # it states no number
        (_part("ANNEXE D'ACCORD"), "doc_1"),
        (_part("COFFEE AGREEMENT 2007"), "doc_1"),
        (_part("PROTOCOL 1", "pro_1"), "doc_1"),
        (_part("Appendix II", "pro_1.anx_1.app_II"), "doc_1"),
        (_part("ANNEXATION OF LANDS"), "doc_1"),
    ],
)
def test_only_a_real_annex_takes_an_annex_number(part: str, path: str) -> None:
    provisions = read_xhtml(_page(part)).units.provisions()
    assert [p.path for p in provisions] == ["txt", path]


def test_a_protocol_before_an_annex_does_not_take_its_number() -> None:
    page = _page(_part("PROTOCOL", "pro_1"), _part("ANNEXE 1", "pro_1.anx_1"))
    provisions = read_xhtml(page).units.provisions()
    # `number` is what the text shows; a `doc`'s place on the page is in its path alone.
    assert [(p.path, p.number) for p in provisions] == [
        ("txt", None),
        ("doc_1", None),
        ("anx_1", "1"),
    ]


def test_a_line_before_the_title_is_text_and_the_title_is_still_the_heading() -> None:
    """The German, French and Dutch pages mark a translated agreement; the English does not."""
    part = '<div class="eli-container"><p>\u00dcBERSETZUNG</p>' + _part("ABKOMMEN")[27:]
    provision = read_xhtml(_page(part)).units.provisions()[1]
    assert (provision.path, provision.heading) == ("doc_1", "ABKOMMEN")
    assert provision.text == "\u00dcBERSETZUNG\nText."


@pytest.mark.parametrize(
    ("number", "line", "kept"),
    [
        ("5", "Article 5", False),
        ("1", "Article premier", False),
        ("1_1", "Artikel 1.1", False),
        ("4", "Article IV", True),
        ("5", "Article 5 (SAA Article 8)", True),
        ("9", "Final provisions", True),
        ("3", "Article 4", True),
    ],
)
def test_an_article_line_is_left_out_only_when_the_path_says_the_same(
    number: str, line: str, *, kept: bool
) -> None:
    page = _page().replace(
        b"<p>Decision.</p>",
        f'<div id="art_{number}"><p class="oj-ti-art">{line}</p><p>Rule.</p></div>'.encode(),
    )
    [article] = read_xhtml(page).units.provisions()
    assert (article.path, article.text) == (f"art_{number}", f"{line}\nRule." if kept else "Rule.")


def test_an_article_with_two_headings_keeps_both() -> None:
    page = _page().replace(
        b"<p>Decision.</p>",
        b'<div id="art_1"><p class="oj-sti-art">Scope</p><p class="oj-sti-art">and aim</p>'
        b"<p>Rule.</p></div>",
    )
    [article] = read_xhtml(page).units.provisions()
    assert (article.heading, article.text) == ("Scope and aim", "Rule.")


def test_the_lines_left_out_are_gone_through_once_not_once_per_child() -> None:
    """Counted, not timed: 20,000 article lines took 3.7 s when each child was compared
    with each of them."""
    passes = 0

    class Titles(list[ET.Element]):
        def __iter__(self) -> Iterator[ET.Element]:
            nonlocal passes
            passes += 1
            return super().__iter__()

    article = ET.Element("div")
    titles = Titles(ET.SubElement(article, "p") for _ in range(50))
    assert xhtml._without(article, titles) == []
    assert passes == 1


LOOSE = """<html xmlns="http://www.w3.org/1999/xhtml"><body>b0
<div class="eli-container">t1<p class="oj-normal">p1</p>t2 <i>t3</i> t4<img src="x"/>t5
 <div class="eli-subdivision" id="cpt_1">c1
  <div class="eli-subdivision" id="art_1">a1<p class="oj-ti-art">Article 1</p>a2
   <div class="eli-title"><p class="oj-sti-art">Scope</p></div>a3<p>p2</p>a4<img src="x"/>a5
  </div>c2</div>t6</div>b1
<div>w1<div class="eli-container">u1<p class="oj-doc-ti">ANNEX I</p>u2<p>p3</p>u3<hr/>u4</div>w2
</div>b2</body></html>"""


def test_text_directly_in_a_container_a_unit_or_the_page_is_kept_in_order() -> None:
    provisions = {p.path: p for p in read_xhtml(LOOSE.encode()).units.provisions()}
    assert list(provisions) == ["txt", "art_1", "anx_I"]
    assert " ".join(provisions["txt"].text.split()) == "b0 t1 p1 t2 t3 t4t5 c1 c2 t6 b1 w1 w2 b2"
    assert provisions["art_1"].heading == "Scope"
    assert provisions["art_1"].text == "a1\na2\na3\np2\na4a5"
    assert provisions["anx_I"].heading == "ANNEX I"
    assert provisions["anx_I"].text == "u1\nu2\np3\nu3u4"


@pytest.mark.parametrize(("header", "language"), [("EN", "EN"), ("EN FR FR", "EN")])
def test_a_header_naming_several_languages_gives_the_editions_own(
    header: str, language: str
) -> None:
    assert read_xhtml(PARTS.format(languages=header).encode()).language == language


def test_the_older_page_header_gives_the_language_and_is_not_text() -> None:
    page = """<html xmlns="http://www.w3.org/1999/xhtml"><body>
    <table><tr><td><p class="hd-date">8.8.2009</p></td><td><p class="hd-lg">NL</p></td>
    <td><p class="hd-ti">Publicatieblad van de Europese Unie</p></td></tr></table>
    <p class="normal">Mededeling.</p></body></html>"""
    text = read_xhtml(page.encode())
    assert text.language == "NL"
    assert [(p.path, p.text) for p in text.units.provisions()] == [("txt", "Mededeling.")]


def test_the_heading_of_a_column_is_text_and_the_page_header_is_not() -> None:
    """Both have a class that begins with `hd-` in a consolidation (W94)."""
    page = """<html xmlns="http://www.w3.org/1999/xhtml"><body>
    <p class="reference">02099R0001 — EN — 01.01.2100 — 001.001</p>
    <table><tr><td><p class="hd-modifiers">Amended by:</p></td><td><p class="hd-toc-1">Official
    Journal</p></td><td><p class="hd-toc-3">date</p></td></tr></table>
    <table><tr><td colspan="2"><p class="hd-column">Vessel length</p></td>
    <td><p class="tbl-norm">&lt; 12 m</p></td></tr>
    <tr><td><p class="hd-column"><span class="modref">▼M1</span> Gear</p></td><td><div/></td>
    <td><p class="tbl-norm">4</p></td></tr></table></body></html>"""
    [text] = read_xhtml(page.encode()).units.provisions()
    assert text.text == "Vessel length | < 12 m\nGear | 4"


def test_the_tables_of_a_real_consolidation() -> None:
    """Regulation (EC) No 1639/2001 as of 2004-09-17, as CELLAR gave it."""
    with zipfile.ZipFile(RECORDED / "xhtml-consolidation-with-tables-32001R1639-en.zip") as archive:
        page = archive.read("32001R1639-en.xhtml")
    lines = [line for p in read_xhtml(page).units.provisions() for line in p.text.splitlines()]
    assert lines.count("Type of fishing technique") == 2
    assert "Vessel length | < 12 m | 12 ≤ 24 m | 24 ≤ 40 m | ≥ 40 m" in lines
    assert (
        "Vessel length | < 10 m | 10 ≤ 12 m | 12 ≤ 18 m | 18 ≤ 24 m | 24 ≤ 40 m | ≥ 40 m" in lines
    )
    assert not any("Amended by" in line or line == "Official Journal" for line in lines)


def test_a_file_of_too_many_elements_is_refused_before_a_tree_is_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def no_tree(_body: bytes) -> None:
        pytest.fail("the tree was built")

    row = b"<tr><td><p>1</p></td></tr>"
    body = b"<html><body><table>" + row * (_xml.MAX_ELEMENTS // 3) + b"</table></body></html>"
    monkeypatch.setattr(ET, "fromstring", no_tree)
    with pytest.raises(ParseError, match=r"holds about 450,\d+ elements, more than 450,000"):
        read_xhtml(body)


def test_closing_tags_do_not_count_as_elements(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_xml, "MAX_ELEMENTS", 4)
    page = (
        b'<html xmlns="http://www.w3.org/1999/xhtml"><body><p class="hd-lg">EN</p>'
        b"<p>a</p></body></html>"
    )
    assert [p.text for p in read_xhtml(page).units.provisions()] == ["a"]


def test_a_page_of_too_many_bytes_is_refused_before_a_tree_is_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Few elements, much text: the element bound does not see it."""

    def no_tree(_body: bytes) -> None:
        pytest.fail("the tree was built")

    monkeypatch.setattr(ET, "fromstring", no_tree)
    body = b"<html><body><p>" + b"a" * xhtml.MAX_BYTES + b"</p></body></html>"
    with pytest.raises(ParseError, match=r"the XHTML is [\d,]+ bytes, more than [\d,]+"):
        read_xhtml(body)


# --- the mark of an EU document (W80) -------------------------------------------------- #

NS = 'xmlns="http://www.w3.org/1999/xhtml"'
CELEX_TITLES = (  # the eight stored pages of 32004D0003(02): no class, no comment, no namespace
    "Geconsolideerde TEKST: 32004D0003(02) \u2014 NL \u2014 03.11.2004",
    "Consolidated TEXT: 32004D0003(02) \u2014 EN \u2014 03.11.2004",
    "Konsolidierter TEXT: 32004D0003(02) \u2014 DE \u2014 03.11.2004",
    "TEXTE consolid\u00e9: 32004D0003(02) \u2014 FR \u2014 03.11.2004",
    "Geconsolideerde TEKST: 32004D0003(02) \u2014 NL \u2014 15.03.2006",
    "Consolidated TEXT: 32004D0003(02) \u2014 EN \u2014 15.03.2006",
    "Konsolidierter TEXT: 32004D0003(02) \u2014 DE \u2014 15.03.2006",
    "TEXTE consolid\u00e9: 32004D0003(02) \u2014 FR \u2014 15.03.2006",
)
MARKED = {
    "OJ header": f'<html {NS}><body><p class="oj-hd-lg">EN</p><p>Text.</p></body></html>',
    "OJ header before 2013": f'<html {NS}><body><p class="hd-lg">EN</p><p>Text.</p></body></html>',
    "ELI container": f'<html {NS}><body><div class="eli-container">Text.</div></body></html>',
    "converter comment": f"<html {NS}><!--CONVEX # converter_version:9.7.0 # generated_on:"
    '20210719-1116--><head/><body><p class="Normal">Text.</p></body></html>',
    "reference line": f'<html {NS}><body><p class="reference">02099R0001 \u2014 EN \u2014 '
    "01.01.2100 \u2014 001.001 \u2014 1</p><p>Text.</p></body></html>",
}


@pytest.mark.parametrize("page", MARKED.values(), ids=MARKED.keys())
def test_a_page_with_one_mark_of_an_eu_document_is_read(page: str) -> None:
    assert [p.text for p in read_xhtml(page.encode()).units.provisions()] == ["Text."]


@pytest.mark.parametrize("title", CELEX_TITLES)
def test_an_old_consolidation_is_known_by_the_line_in_its_title(title: str) -> None:
    page = f"<html><head><title>{title}</title></head><body><p>Text.</p></body></html>"
    assert [p.text for p in read_xhtml(page.encode()).units.provisions()] == ["Text."]


@pytest.mark.parametrize(
    "page",
    [
        f'<html {NS}><head><title>Sign in</title></head><body><form action="/login"><p>Your '
        'account</p><input type="password" name="p"/></form></body></html>',
        f"<html {NS}><head><title>Subscribe</title></head><body><p>This text is for "
        "subscribers.</p></body></html>",
        # what a web page can share with an EU page: common classes, the number asked for
        f"<html {NS}><head><title>Sign in to read 32004D0003(02)</title></head><body>"
        '<p class="normal">32004D0003(02)</p><p class="reference">Error 12</p></body></html>',
        f"<html {NS}><body><p>A page without a title.</p></body></html>",
    ],
    ids=["login", "payment", "looks alike", "no title"],
)
def test_a_page_without_a_mark_of_an_eu_document_is_refused(page: str) -> None:
    with pytest.raises(WebPageError, match="no mark of an EU document"):
        read_xhtml(page.encode())


def test_the_refusal_names_the_pages_title_on_one_line_and_cut_short() -> None:
    page = (
        f"<html {NS}><head><title> Sign\n in {'x' * 500}</title></head><body><p>a</p></body></html>"
    )
    with pytest.raises(ParseError) as refused:
        read_xhtml(page.encode())
    assert "(title 'Sign in xxx" in str(refused.value)
    assert "\n" not in str(refused.value)
    assert len(str(refused.value)) < 200


@pytest.mark.parametrize("name", ["reference", "hd-lg"])
def test_elements_inside_one_another_are_read_once(name: str) -> None:
    """60,000 of them took 19 s when the text of each was read, and all that it holds."""
    deep = f'<p class="{name}">' * 60_000 + "</p>" * 60_000
    page = ET.fromstring(f"<body>{deep}</body>")  # noqa: S314 - our own text
    began = time.process_time()
    assert xhtml._language(page) is None
    if name == "reference":
        assert not xhtml._is_marked(page, b"")
    assert time.process_time() - began < 3


REFERENCE_LINE = "02099R0001 \u2014 EN \u2014 01.01.2100"


@pytest.mark.parametrize(
    ("inner", "language"),
    [
        ('<p class="hd-lg">FR EN</p>', "FR"),
        ('<div><p class="reference hd-lg">FR</p></div>', "FR"),
        (f'</p><p class="reference">{REFERENCE_LINE}</p><p>', "EN"),
        (f'</p><p class="hd-lg"> </p><p class="reference">{REFERENCE_LINE}</p><p>', "EN"),
    ],
)
def test_a_language_is_found_inside_and_after_a_line_that_states_none(
    inner: str, language: str
) -> None:
    page = ET.fromstring(f'<body><p class="reference">Error 12{inner}</p></body>')  # noqa: S314
    assert xhtml._is_marked(page, b"")
    assert xhtml._language(page) == language

"""The XHTML reader on a consolidation-shaped page: units, headings, tables, markers.

The recorded XHTML fixture is a short OJ C notice with no articles; this page has the
shape of CELLAR's consolidated XHTML (an `eli-container` with `art_N` and `anx_N`
subdivisions, a reference line, a disclaimer and amendment markers).
"""

import xml.etree.ElementTree as ET

import pytest

from lawc.collectors.base import ParseError
from lawc.collectors.eu_cellar import _xml
from lawc.collectors.eu_cellar.xhtml import read_xhtml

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


def test_every_part_of_a_page_is_read_in_order_as_the_formex_annex_files_are() -> None:
    text = read_xhtml(PARTS.format(languages="EN").encode())
    assert text.title == "Council Decision 2099/1"
    provisions = {p.path: p for p in text.units.provisions()}
    # The later parts are annexes: numbered by their title, else by their position.
    assert list(provisions) == ["txt", "art_1", "anx_I", "anx_2", "anx_II", "anx_4"]
    assert provisions["art_1"].text == "Approved."
    assert provisions["anx_I"].heading == "ANNEX I Framework Convention"
    assert provisions["anx_I"].text == "Article 1\nUse of terms.\nA | 12"
    assert provisions["anx_2"].heading == "PROTOCOL on trade"
    assert provisions["anx_2"].text == "The Parties agree."
    assert provisions["anx_II"].text == "Tariffs."
    assert (provisions["anx_4"].heading, provisions["anx_4"].text) == (None, "A declaration.")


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
    page = b'<html xmlns="http://www.w3.org/1999/xhtml"><body><p>a</p><p>b</p></body></html>'
    assert [p.text for p in read_xhtml(page).units.provisions()] == ["a\nb"]

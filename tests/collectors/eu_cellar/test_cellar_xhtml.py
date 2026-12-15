"""The XHTML reader on a consolidation-shaped page: units, headings, tables, markers.

The recorded XHTML fixture is a short OJ C notice with no articles; this page has the
shape of CELLAR's consolidated XHTML (an `eli-container` with `art_N` and `anx_N`
subdivisions, a reference line, a disclaimer and amendment markers).
"""

import pytest

from lawc.collectors.base import ParseError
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

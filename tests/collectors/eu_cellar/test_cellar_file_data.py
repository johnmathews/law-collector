"""The data that a Formex file holds about itself is no text of the law (W86).

`BIB.INSTANCE`, `FAM.COMP` and their like give page numbers, dates and CELEX numbers. In a law
with articles they stand apart from the text. 18 consolidated laws without articles, such as
42010X1113(02), have them in the element that also holds the text.
"""

import io
import zipfile

import pytest

from lawc.collectors.eu_cellar.formex import read_formex

DATA = [
    "<BIB.INSTANCE><DOCUMENT.REF><COLL>L</COLL></DOCUMENT.REF><LG.DOC>EN</LG.DOC></BIB.INSTANCE>",
    "<FAM.COMP><BIB.DATA><NO.CELEX>42010X1113(02)</NO.CELEX></BIB.DATA></FAM.COMP>",
    "<INFO.CONSLEG><DATE>20101113</DATE></INFO.CONSLEG>",
]


def law(body: str) -> str:
    buffer = io.BytesIO()
    main = '<DOC><FMX><DOC.MAIN.PUB><REF.PHYS FILE="CL.xml"/></DOC.MAIN.PUB></FMX></DOC>'
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("CL.doc.xml", main)
        archive.writestr("CL.xml", f"<CONS.ACT><CONS.DOC>{body}</CONS.DOC></CONS.ACT>")
    provisions = read_formex(buffer.getvalue()).units.provisions()
    return "\n".join(f"{p.path}: {p.heading or ''}: {p.text}" for p in provisions)


@pytest.mark.parametrize("data", DATA)
def test_beside_the_text_of_a_law_without_articles(data: str) -> None:
    assert law(f"<GR.SEQ>{data}<P>Brakes shall hold.</P></GR.SEQ>") == "txt: : Brakes shall hold."


@pytest.mark.parametrize("data", DATA)
def test_the_words_behind_it_are_text(data: str) -> None:
    assert law(f"<GR.SEQ><P>Brakes {data} shall hold.</P></GR.SEQ>") == "txt: : Brakes shall hold."


@pytest.mark.parametrize("data", DATA)
def test_in_an_article_and_in_an_annex(data: str) -> None:
    article = f'<ARTICLE IDENTIFIER="001"><ALINEA>{data}<P>Hold.</P></ALINEA></ARTICLE>'
    contents = f"<CONTENTS><GR.SEQ>{data}<P>Tests.</P></GR.SEQ></CONTENTS>"
    annex = f"<CONS.ANNEX><TITLE><TI><P>ANNEX I</P></TI></TITLE>{contents}</CONS.ANNEX>"

    assert law(article + annex) == "art_1: : Hold.\nanx_I: ANNEX I: Tests."

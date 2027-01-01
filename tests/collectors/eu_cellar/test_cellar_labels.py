"""What stands in an article's label and in a point's number besides the number (W60).

The label of an article becomes its number and its path. Words behind the number were lost,
and so was a quotation mark in front of the number of a point. All labels here but the last
two are from stored EU files.
"""

import xml.etree.ElementTree as ET

import pytest

from lawc.collectors.base import NormalizedProvision
from lawc.collectors.eu_cellar.formex import _article
from lawc.collectors.eu_cellar.text import Units, render


def tree(xml: str) -> ET.Element:
    return ET.fromstring(xml)  # noqa: S314 - written here


def article(label: str, heading: str = "") -> NormalizedProvision:
    units = Units()
    title = f"<STI.ART>{heading}</STI.ART>" if heading else ""
    xml = (
        f"<ARTICLE IDENTIFIER='007'><TI.ART>{label}</TI.ART>{title}<ALINEA>Text.</ALINEA></ARTICLE>"
    )
    _article(tree(xml), units, included=False)
    (provision,) = units.provisions()
    assert (provision.path, provision.number, provision.text) == ("art_7", "7", "Text.")
    return provision


@pytest.mark.parametrize(
    ("label", "heading"),
    [
        ("Article 7 (new)", "(new)"),
        ("Artikel 7 (nieuw)", "(nieuw)"),
        ("Article 3, paragraphe 2, point d)", "paragraphe 2, point d)"),
        ("Artikel 1 Nummer 8 Buchstabe b", "Nummer 8 Buchstabe b"),
        ("Artikel 3, lid 2, punt d)", "lid 2, punt d)"),
        ("Article 1er, paragraphe (8), point b)", "paragraphe (8), point b)"),
        ("Article 51 on re-use and refill states:", "on re-use and refill states:"),
        ("Article 9 A (renuméroté en tant qu'article 10)", "(renuméroté en tant qu'article 10)"),
        ("Article 2 \u2013 Seat", "Seat"),
        ("Article 9 A new rule", "A new rule"),
        ("Article 5 - L'objet", "L'objet"),
        ("Article 5 E-commerce rules", "E-commerce rules"),
        ("Article 5 a) Scope", "Scope"),
        ("Article 5 Strategies", "Strategies"),
        ("Article 5 Artificial intelligence", "Artificial intelligence"),
        ("Article 5 Articles of association", "Articles of association"),
        ("Article 5a \u2013 Scope", "Scope"),
        ("Article 3 bis \u2013 Title", "Title"),
        ("Article 1 octies quinquies: Title", "Title"),
        ("Article 10.17 Scope", "Scope"),
        ("Articles 3 and 4 Scope", "Scope"),
        ("Article IV Scope", "Scope"),
        ("Article 5 (ex Article 7)", "(ex Article 7)"),
        ("Artikel 57h [Artikel 57f]", "[Artikel 57f]"),
        ("Article premier \u2013 Objet", "Objet"),
        (
            "(Er zijn geen artikelen 98 tot en met 110)",
            "(Er zijn geen artikelen 98 tot en met 110)",
        ),
        # Words in front of the number: the label is a sentence, and is kept whole.
        ("(Articles 98 to 110: free)", "(Articles 98 to 110: free)"),
        (
            "In Artikel 51 \u00fcber Mehrweg hei\u00dft es:",
            "In Artikel 51 \u00fcber Mehrweg hei\u00dft es:",
        ),
    ],
)
def test_words_behind_the_number_become_the_heading(label: str, heading: str) -> None:
    assert article(label).heading == heading
    assert article(label, "Scope").heading == f"{heading} Scope"


@pytest.mark.parametrize(
    "label",
    [
        "Article 7",
        "ARTICLE 10.17",
        "Article 5a",
        "Article 3 bis",
        "Artikel 14 -bis",
        "Article premier",
        "Article premier ter",
        "Article 1er",
        "Article 1erbis",
        "Article 1eroctiesquinquies",
        "Artikel 1 bister",
        "L'article 1er undecies",
        "Artikel 2 novodecies bis",
        "Artikel 369 quinvicies bis",
        "Article 11 quarter",
        "Article IIIbis",
        "Article XIVbis",
        "Articles 3 and 4",
        "Artikel 24, 25 en 26",
        "Artikelen 20, 21 en 22",
        "Article1",
        "\u201aArtikel 6",
        "Article 1 premier",
        "4.Article 4",
        "Sole Article",
        "ARTICLE LIMINAIRE",
        "Artikel 2ab",
        "Artikel 59 \u2014 bis",
        "Artikel 160 a bis 160 c",
        "Artikelen 160 tot en met 160 C",
        "Article 34 quinter",
        "Artic&lt;le premier",
        "Article premier (10) (15)",
        "5 b artikla",
        "Article 5 a-bis",
        "Article 5 a)",
        "Article 3 a bis",
        "Article 369zc",
        "Articles 3 \u00e0 5",
        "Artikel 3 t/m 5",
        "Einziger Artikel",
        "Section 245",
        "Articles 3 to 5",
        "",
    ],
)
def test_a_label_that_is_a_number_gives_no_heading(label: str) -> None:
    assert article(label).heading is None
    assert article(label, "Scope").heading == "Scope"


@pytest.mark.parametrize(
    ("label", "text"),
    [
        ("Article 7 (new)", "Article 7 (new)"),
        ("(Articles 98 to 110: free)", "(Articles 98 to 110: free)"),
        ("Article 7", None),
    ],
)
def test_the_words_in_the_label_of_an_article_without_a_text(label: str, text: str | None) -> None:
    # It is no provision of its own, before as now: its label is a line of the running text.
    units = Units()
    _article(tree(f"<ARTICLE><TI.ART>{label}</TI.ART></ARTICLE>"), units, included=False)
    assert {p.path: p.text for p in units.provisions()} == ({"txt": text} if text else {})


def test_a_quotation_mark_in_front_of_a_number_is_kept() -> None:
    start, end = "<QUOT.START CODE='2018'/>", "<QUOT.END CODE='2019'/>"
    point = f"<NP><NO.P>{start}9.</NO.P><TXT>New text.{end}</TXT></NP>"
    paragraph = f"<PARAG><NO.PARAG>{start}2.</NO.PARAG><ALINEA>Text</ALINEA></PARAG>"
    assert render(tree(f"<P>{point}{paragraph}</P>")) == [
        "\u20189. New text.\u2019",
        "\u20182. Text",
    ]

"""The second reading (W88): does what we show say the same as the source's file?

It shares no code with the reader. So these tests give it a file and a text that differs from it
in one known way, and the real files with what the reader gives and what a careless one would.
"""

import ast
import io
import itertools
import json
import math
import re
import sys
import time
import zipfile
from collections.abc import Callable, Mapping, Sequence
from datetime import date
from pathlib import Path
from typing import NamedTuple
from xml.sax.saxutils import escape

import pytest

from lawc.collectors.base import ParseError
from lawc.collectors.eu_cellar import second_reading
from lawc.collectors.eu_cellar.formex import read_formex
from lawc.collectors.eu_cellar.second_reading import Reading, read_again
from lawc.collectors.registry import RegisteredSource
from lawc.runs.replay import fixtures_of
from lawc.runs.text_check import second_reader

RECORDED = Path(__file__).parent / "recorded" / "careless-reader.json"
TABLE = (
    '<TBL COLS="3"><CORPUS><ROW><CELL COL="1">Oil</CELL><CELL COL="2"/><CELL COL="3">12</CELL>'
    "</ROW></CORPUS></TBL>"
)

OTHER_SIGNS = "∑∏∫∆∂∞∈∃∝\u223c~≅≡≝≪≫⩽⩾→←↑↓⇒↔●○□■☐☑☒★♂♀\u2032″†‡§&*#@№®©™¢\\▌\uf106"

_ids = itertools.count(1)


class Shown(NamedTuple):
    path: str
    number: str | None
    heading: str | None
    text: str


def marked(inside: str, action: str = "DELETED", step: int = 1, act: str = "32025D1096") -> str:
    """`inside` between the two marks of a change, made in the consolidation's `step`."""
    n = f"{step:03}001M{next(_ids):06}"
    begin = f'<?CLG.MDFO ID="O{n}" IDREF="C{n}" ACTION="{action}" ACTIVE.DOC="{act}"?>'
    return f'{begin}{inside}<?CLG.MDFC ID="C{n}" IDREF="O{n}"?>'


def consolidation(terms: str, annexes: str = "", language: str = "EN") -> bytes:
    text = (
        f"<CONS.ACT><CONS.DOC><BIB.INSTANCE><LG.DOC>{language}</LG.DOC></BIB.INSTANCE>"
        f"<ENACTING.TERMS>{terms}</ENACTING.TERMS>{annexes}</CONS.DOC></CONS.ACT>"
    )
    sheet = '<DOC><FMX><DOC.MAIN.PUB><REF.PHYS FILE="CL.xml"/></DOC.MAIN.PUB></FMX></DOC>'
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("CL.doc.xml", sheet)
        archive.writestr("CL.xml", text)
    return buffer.getvalue()


def article(number: int, body: str) -> str:
    title = f"<TI.ART>Article {number}</TI.ART>"
    return f'<ARTICLE IDENTIFIER="{number:03}">{title}{body}</ARTICLE>'


def alinea(text: str) -> str:
    return f"<ALINEA>{text}</ALINEA>"


def annex(number: str, contents: str) -> str:
    title = f"<TITLE><TI><P>ANNEX {number}</P></TI></TITLE>"
    return f"<CONS.ANNEX>{title}<CONTENTS>{contents}</CONTENTS></CONS.ANNEX>"


def shown_by_the_reader(body: bytes) -> tuple[list[Shown], set[str]]:
    read = read_formex(body)
    units = [Shown(p.path, p.number, p.heading, p.text) for p in read.units.provisions()]
    return units, set(read.deleted)


def reading(
    body: bytes, shown: Sequence[Shown] | None = None, deleted: Sequence[str] = ()
) -> Reading:
    if shown is None:
        shown, gone = shown_by_the_reader(body)
        deleted = sorted(gone)
    found = read_again(body, shown, deleted)
    assert found is not None
    return found


def processor_time(work: Callable[[], object]) -> float:
    """Seconds of this process alone: on the clock a busy machine makes any code slow."""
    began = time.process_time()
    work()
    return time.process_time() - began


def changed(shown: Sequence[Shown], old: str, new: str) -> list[Shown]:
    assert any(old in unit.text for unit in shown)
    return [unit._replace(text=unit.text.replace(old, new)) for unit in shown]


# --- what it finds ------------------------------------------------------------------- #


def test_the_text_of_the_file_is_no_difference() -> None:
    body = consolidation(article(1, alinea("Oil is a fuel.")) + article(2, TABLE))
    found = reading(body)
    assert not found.differs
    assert found.unknown == {}


def test_words_that_we_do_not_show() -> None:
    body = consolidation(article(1, alinea("Oil is a fuel.") + alinea("Gas is one too.")))
    shown, _ = shown_by_the_reader(body)
    found = reading(body, changed(shown, "Gas is one too.", ""))
    assert found.missing == len("Gasisonetoo")
    assert found.differs


def test_a_heading_that_stands_twice_hides_no_missing_word() -> None:
    body = consolidation(article(1, "<STI.ART>Not oil</STI.ART>" + alinea("Oil is not a fuel.")))
    shown, _ = shown_by_the_reader(body)
    twice = [unit._replace(heading="Not oil", text="Not oil\nOil is not a fuel.") for unit in shown]
    assert not reading(body, twice).differs
    assert reading(body, changed(twice, "is not a", "is a")).missing == 3


def test_deleted_words_that_we_show() -> None:
    body = consolidation(article(1, alinea("Oil is a fuel.") + marked(alinea("Gas is one too."))))
    shown, _ = shown_by_the_reader(body)
    found = reading(body, changed(shown, "Oil is a fuel.", "Oil is a fuel.\nGas is one too."))
    assert set(found.kinds) == {"extra"}


def test_a_value_in_the_column_of_an_empty_cell() -> None:
    body = consolidation(article(1, TABLE))
    shown, _ = shown_by_the_reader(body)
    row = next(line for unit in shown for line in unit.text.split("\n") if "Oil" in line)
    found = reading(body, changed(shown, row, "Oil | 12"))
    assert (found.missing, found.extra, found.rows) == (0, 0, 1)


def test_two_articles_that_changed_places() -> None:
    first, second = "Oil is a fuel of the old kind.", "Gas is a fuel of the new kind."
    body = consolidation(article(1, alinea(first)) + article(2, alinea(second)))
    shown, _ = shown_by_the_reader(body)
    assert reading(body, shown).order == 0
    one, two = (u for u in shown if u.path.startswith("art_"))
    swapped = [one._replace(text=two.text), two._replace(text=one.text)]
    found = reading(body, swapped)
    assert (found.missing, found.extra) == (0, 0)
    assert found.order > 0


def test_two_paragraphs_that_changed_places() -> None:
    first, second = "Oil is a fuel of the old kind.", "Gas is a fuel of the new kind."
    body = consolidation(article(1, alinea(first) + alinea(second)))
    shown, _ = shown_by_the_reader(body)
    text = shown[0].text
    swapped = text.replace(first, "@").replace(second, first).replace("@", second)
    assert reading(body, [shown[0]._replace(text=swapped)]).order == 1


def test_an_article_with_the_number_of_another() -> None:
    body = consolidation(article(1, alinea("Oil.")) + article(2, alinea("Gas.")))
    shown, _ = shown_by_the_reader(body)
    wrong = [
        unit._replace(number="3", path="art_3") if unit.path == "art_2" else unit for unit in shown
    ]
    found = reading(body, wrong)
    assert found.order == 1
    assert "2" in found.sample["order"]
    assert "3" in found.sample["order"]


@pytest.mark.parametrize(
    ("title", "number"),
    [
        ("Article premier", "1"),
        ("Article 2 bis", "2A"),
        ("Artikel 4undecies", "4J"),
        ("Article 16 duodecies", "16K"),
        ("Article 9 terdecies", "9L"),
        ("Artikel 3 ter decies", "3L"),
        ("Artikel 1 noviesdecies", "1R"),
        ("Article 2 bis ter", "2AB"),
        ("Article 1er", "1"),
        ("Article 1er bis", "1A"),
        ("Artikel 98 bis 110 (frei)", "111"),
        ("Artikel 1w", "1W"),
        ("Enig artikel", "1"),
        ("Article 1.001", "1-001"),
    ],
)
def test_numbers_that_are_written_in_two_ways(title: str, number: str) -> None:
    body = consolidation(f"<ARTICLE><TI.ART>{title}</TI.ART>{alinea('Oil is a fuel.')}</ARTICLE>")
    assert reading(body, [Shown(f"art_{number}", number, None, "Oil is a fuel.")]).order == 0


@pytest.mark.parametrize(
    ("title", "number"),
    [
        ("Article 2", "3"),
        ("Article 2b", "2A"),
        ("Article 2 B", "2A"),
        ("Article 2 bis", "3A"),
        ("Article 2 bis", "2B"),
        ("Article 2 ter", "2"),
        ("Artikel 4undecies", "4K"),
    ],
)
def test_a_number_that_is_another(title: str, number: str) -> None:
    body = consolidation(f"<ARTICLE><TI.ART>{title}</TI.ART>{alinea('Oil is a fuel.')}</ARTICLE>")
    assert reading(body, [Shown(f"art_{number}", number, None, "Oil is a fuel.")]).order == 1


@pytest.mark.parametrize("title", [f"Article 1{'terdecies' * 26}z", f"Article {'1' * 200_000}z"])
def test_a_title_that_is_made_to_take_long(title: str) -> None:
    body = consolidation(f"<ARTICLE><TI.ART>{title}</TI.ART>{alinea('Oil is a fuel.')}</ARTICLE>")
    shown = [Shown("art_1", "1", None, "Oil is a fuel.")]
    assert processor_time(lambda: reading(body, shown)) < 2  # 0.01; once 18 and 30


def _many_deleted(article_2: str, count: int, title: str) -> Callable[[], Reading]:
    """To compare `count` deleted articles with one number, of which we show the lines of two."""
    gone = named_act("32025D1096", title) + article(1, alinea("Oil.")) + marked(article_2 * count)
    lines = [Shown(f"art_2@{n}", "2", None, f"Deleted by {title[:-2]}") for n in range(2, 4)]
    body, ours = consolidation(gone), [Shown("art_1", "1", None, "Oil."), *lines]
    return lambda: reading(body, ours, [unit.path for unit in lines])


WITH_A_TITLE = '<ARTICLE IDENTIFIER="002"><TI.ART>Article 2</TI.ART></ARTICLE>'


def test_many_deleted_articles_and_a_long_title() -> None:
    compare = _many_deleted(WITH_A_TITLE, 3_000, f"Regulation {'1 ' * 60_000}x")
    assert compare().differs
    assert processor_time(compare) < 2  # 0.1; 5.5 when each line was compared with the title anew


@pytest.mark.parametrize("article_2", [WITH_A_TITLE, '<ARTICLE IDENTIFIER="002"/>'])
def test_the_time_for_many_deleted_articles_grows_with_their_number(article_2: str) -> None:
    few, many = (_many_deleted(article_2, count, "Regulation 1") for count in (5_000, 40_000))
    assert many().differs
    # Eight times as many take 6 to 8 times as long. With the square of the number it was 24 to 40.
    one = min(processor_time(few) for _ in range(3))
    assert any(processor_time(many) < 15 * one for _ in range(3))


def test_a_title_and_a_hidden_number_that_disagree() -> None:
    odd = "<ARTICLE IDENTIFIER='003'><TI.ART>Article 2</TI.ART>" + alinea("Gas.") + "</ARTICLE>"
    body = consolidation(article(1, alinea("Oil.")) + odd)
    found = reading(body)
    assert (found.differs, found.kinds, found.contradicts) == (False, {}, 1)
    assert found.sample["number"] == "art_3 has the number 3, its title in the file is Article 2"
    shown, _ = shown_by_the_reader(body)  # a number that is neither is a difference
    wrong = [u._replace(number="4", path="art_4") if u.number == "3" else u for u in shown]
    assert reading(body, wrong).order == 1


@pytest.mark.parametrize(
    ("title", "hidden"),
    [
        ("Article 22 quater", "022"),
        ("Artikel 5 ter", "005A"),
        ("Article 9 ter", "009AA"),
        ("Article 12bis", "012"),
    ],
)
def test_a_numeral_that_the_hidden_number_does_not_have(title: str, hidden: str) -> None:
    """The file is at odds with itself: counted, and no difference."""
    odd = f'<ARTICLE IDENTIFIER="{hidden}"><TI.ART>{title}</TI.ART>{alinea("Gas.")}</ARTICLE>'
    found = reading(consolidation(article(1, alinea("Oil.")) + odd))
    assert (found.kinds, found.contradicts) == ({}, 1)
    assert title in found.sample["number"]


@pytest.mark.parametrize(
    ("path", "wrong"),
    [
        ("art_5", "art_50"),
        ("art_5", "art_5@3"),
        ("art_5", "art_5a"),
        ("art_5", "art"),
        ("art_5", "rct_5"),
        ("rct_10", "rct_1"),
        ("rct_10", "rct_10@2"),
        ("anx_I", "anx_II"),
        ("anx_I", "anx_I@2"),
    ],
)
def test_a_path_that_is_not_that_of_the_number(path: str, wrong: str) -> None:
    recital = "<CONSID><NP><NO.P>(10)</NO.P><TXT>Oil is a fuel.</TXT></NP></CONSID>"
    body = consolidation(recital + article(5, alinea("Oil.")), annex("I", "<P>Coal.</P>"))
    shown, _ = shown_by_the_reader(body)
    assert not reading(body, shown).differs
    ours = [u._replace(path=wrong) if u.path == path else u for u in shown]
    assert reading(body, ours).kinds == {"order": 1}


def test_two_articles_of_one_number_have_two_paths() -> None:
    body = consolidation(article(5, alinea("Oil.")) + article(5, alinea("Gas.")))
    shown, _ = shown_by_the_reader(body)
    assert [unit.path for unit in shown] == ["art_5", "art_5@2"]
    assert not reading(body, shown).differs
    assert reading(body, [shown[0], shown[1]._replace(path="art_5")]).kinds == {"order": 1}
    assert reading(body, [shown[0], shown[1]._replace(path="art_5@3")]).kinds == {"order": 1}


@pytest.mark.parametrize(
    ("number", "path"), [("1", "rct_1"), ("0", "rct_0"), ("101", "rct_101"), (None, "rct@1")]
)
def test_a_recital_with_a_piece_of_its_number(number: str | None, path: str) -> None:
    recital = "<CONSID><NP><NO.P>(10)</NO.P><TXT>Oil is a fuel.</TXT></NP></CONSID>"
    body = consolidation(recital + article(5, alinea("Oil.")))
    shown, _ = shown_by_the_reader(body)
    assert shown[0].path == "rct_10"
    ours = [shown[0]._replace(number=number, path=path), shown[1]]
    assert reading(body, ours).kinds == {"order": 1}


@pytest.mark.parametrize("own", ["7a", "a", "Article 7a", "7a (new)"])
def test_the_number_of_an_article_in_front_of_its_text(own: str) -> None:
    title = '<ARTICLE IDENTIFIER="007A"><TI.ART>Article 7a (new)</TI.ART>'
    body = consolidation(f"{title}<STI.ART>Fuels</STI.ART>{alinea('Oil.')}</ARTICLE>")
    assert not reading(body, [Shown("art_7A", "7A", "(new) Fuels", "Oil.")]).differs
    assert reading(body, [Shown("art_7A", "7A", f"{own} Fuels", "Oil.")]).differs


def _annex_called(title: str) -> bytes:
    head = f"<TITLE><TI><P>{title}</P></TI></TITLE>"
    annexes = annex("I", "<P>Gas.</P>") + f"<CONS.ANNEX>{head}<P>Oil.</P></CONS.ANNEX>"
    return consolidation(article(1, alinea("Coal.")), annexes)


@pytest.mark.parametrize(
    ("title", "number", "named"),
    [
        ("ANNEX III", "III", 0),
        ("ANNEX III Vessels", "2", 1),  # the last word is no number, so we show the place
        ("PROTOKOLL (Nr. 4) der Satzung", "2", 1),
        ("ANNEX V-A", "2", 1),
        ("ANNEX II A", "2", 1),
        ("ANNEX II Vessels", "2", 0),
        ("Vessels of the parties", "2", 0),
        ("ANNEX to Decision 3 of the Council", "2", 0),
    ],
)
def test_an_annex_that_has_another_number_in_its_title(title: str, number: str, named: int) -> None:
    """We show its place then: no alarm, but it is counted."""
    body = _annex_called(title)
    shown, _ = shown_by_the_reader(body)
    assert shown[-1].number == number
    found = reading(body, shown)
    assert (found.kinds, found.other_number) == ({}, named)
    assert ("other_number" in found.sample) == bool(named)


@pytest.mark.parametrize("wrong", ["2", "II", "IIII", "4"])
def test_the_number_at_the_end_of_its_title_is_the_number_of_an_annex(wrong: str) -> None:
    body = _annex_called("ANNEX 4 III")
    shown, _ = shown_by_the_reader(body)
    ours = [*shown[:-1], shown[-1]._replace(number=wrong, path=f"anx_{wrong}")]
    assert reading(body, ours).kinds == {"order": 1}


@pytest.mark.parametrize("heading", [None, "ANNEX", "II", "ANNEX III"])
def test_a_title_that_is_lost_where_the_text_begins_with_it_too(heading: str | None) -> None:
    title = "<TITLE><TI><P>ANNEX II</P></TI></TITLE>"
    twice = f"<CONS.ANNEX>{title}<P>ANNEX II is replaced.</P></CONS.ANNEX>"
    body = consolidation(article(1, alinea("Oil.")), annex("I", "<P>Gas.</P>") + twice)
    shown, _ = shown_by_the_reader(body)
    assert shown[-1].heading == "ANNEX II"
    assert not reading(body, shown).differs
    found = reading(body, [*shown[:-1], shown[-1]._replace(heading=heading)])
    assert found.differs
    assert "anx_II" in next(iter(found.sample.values()))


@pytest.mark.parametrize(
    ("heading", "text"),
    [
        ("Oil is", "Oil is a fuel.\nGas is one."),  # it stands twice
        ("Oil is a fuel.", "Oil is a fuel.\nGas is one."),
        ("Oil is a fuel.", "Gas is one."),  # the first line has become the heading
        ("Oil is a", "fuel.\nGas is one."),
    ],
)
def test_a_heading_of_an_article_that_has_none_in_the_file(heading: str, text: str) -> None:
    body = consolidation(article(1, alinea("Oil is a fuel.") + alinea("Gas is one.")))
    [ours], _ = shown_by_the_reader(body)
    assert not reading(body, [ours]).differs
    found = reading(body, [ours._replace(heading=heading, text=text)])
    assert set(found.kinds) == {"extra"}
    assert "the title of art_1" in found.sample["extra"]


@pytest.mark.parametrize("heading", ["7", "Article 7", "e 7"])
def test_a_heading_made_of_the_number_in_the_title(heading: str) -> None:
    """The article's text begins with the same figure, so the words alone do not show it."""
    body = consolidation(article(7, alinea(f"{heading} days are enough.")))
    [ours], _ = shown_by_the_reader(body)
    assert not reading(body, [ours]).differs
    found = reading(body, [ours._replace(heading=heading)])
    assert set(found.kinds) == {"extra"}
    assert "the title of art_7" in found.sample["extra"]


@pytest.mark.parametrize("title", ["Article 7 (new)", "Article 7 Oil", "Article 7: Oil"])
def test_a_heading_of_words_behind_the_number_in_the_title(title: str) -> None:
    words = title.removeprefix("Article 7").strip(": ")
    text = alinea(f"{words} and more.")
    body = consolidation(f'<ARTICLE IDENTIFIER="007"><TI.ART>{title}</TI.ART>{text}</ARTICLE>')
    shown = [Shown("art_7", "7", words, f"{words} and more.")]
    assert not reading(body, shown).differs


@pytest.mark.parametrize(
    ("title", "heading"),
    [
        ("Articles 4 and 5", "5"),
        ("Articles 4 and 5", "and 5"),
        ("Articles 98 to 110", "110"),
        ("Articles 4, 5 et 6", "6"),
        ("Article IV", "IV"),
        ("Article IV", "Article IV"),
        ("Artikelen 107 tot en met 114", "114"),
        ("Artikelen 107 tot en met 114", "tot en met 114"),
        ("Artikelen 4 t/m 6", "6"),
        ("ARTICLES 4 AND 5", "5"),
        ("Articles 4\u20146", "6"),
        ("Articles I, II and III", "III"),
        ("Article 2 quinvicies", "quinvicies"),
        ("Article 118 quarter", "quarter"),
        ("Artikel III bis", "bis"),
        ("Article IV a", "a"),
        ("Artikel 7 (7)", "(7)"),
        ("Article 23 (A)", "(A)"),
    ],
)
def test_a_heading_made_of_another_number_in_the_title(title: str, heading: str) -> None:
    text = f"{heading} days are enough."
    body = consolidation(f"<ARTICLE><TI.ART>{title}</TI.ART>{alinea(text)}</ARTICLE>")
    [ours], _ = shown_by_the_reader(body)
    assert ours.heading is None
    assert not reading(body, [ours]).differs
    assert set(reading(body, [ours._replace(heading=heading)]).kinds) == {"extra"}


@pytest.mark.parametrize(
    ("words", "right", "wrong"),
    [
        ("Oil < 5", "Oil < 5", ["Oil 5", "Oil > 5", "Oil < 5 %"]),
        ("Oil +5", "Oil +5", ["Oil -5", "Oil 5"]),
        ("Oil 5 %", "Oil 5 %", ["Oil 5", "% Oil 5"]),
        (": Oil 5 %", "Oil 5 %", ["Oil 5"]),
        ("\u2013 Oil", "Oil", ["+ Oil"]),
        ("\u2013 5 tonnes", "5 tonnes", ["+ 5 tonnes"]),
        ("< 5 tonnes", "< 5 tonnes", ["5 tonnes", "> 5 tonnes"]),
        ("MIX < 5", "MIX < 5", ["MIX 5"]),
    ],
)
def test_a_sign_that_is_lost_in_the_words_of_a_title(
    words: str, right: str, wrong: Sequence[str]
) -> None:
    """An article without a subtitle, whose title goes on behind the number."""
    for text in ("Gas is one.", f"{right} is one."):
        body = consolidation(
            f'<ARTICLE IDENTIFIER="007"><TI.ART>Article 7 {escape(words)}</TI.ART>'
            f"{alinea(escape(text))}</ARTICLE>"
        )
        shown = Shown("art_7", "7", right, text)
        assert not reading(body, [shown]).differs, text
        for heading in wrong:
            found = reading(body, [shown._replace(heading=heading)])
            assert set(found.kinds) == {"signs"}, (text, heading)


def test_a_title_with_a_very_long_gap_takes_no_time() -> None:
    title = f"Article 7 Oil{' ' * 200_000}5"
    took = processor_time(lambda: second_reading._last_words(title, "5"))
    assert took < 2  # every place in the gap was a new beginning of a search


@pytest.mark.parametrize("number", ["7 (1)", "IV"])
@pytest.mark.parametrize("word", [" bis", " and", " ter bis", " (1)", " -"])
def test_a_title_that_says_one_word_thousands_of_times(number: str, word: str) -> None:
    """`bis` is a word between two numbers and one behind a number: each could be either."""
    title = f"Article {number}{word * 16_000} Oil"
    body = consolidation(f"<ARTICLE><TI.ART>{title}</TI.ART>{alinea('Gas.')}</ARTICLE>")
    shown = [Shown("art_7", "7", "Oil", "Gas.")]
    assert processor_time(lambda: reading(body, shown)) < 2  # 0.1; ` bis` once took 12


@pytest.mark.parametrize("title", ["Article vi Oil", "Sole article mix of oil"])
def test_a_roman_number_in_a_title_has_capitals(title: str) -> None:
    """In small letters it is a word, such as `mix`, so what stands behind it is no heading."""
    body = consolidation(f"<ARTICLE><TI.ART>{title}</TI.ART>{alinea('Gas.')}</ARTICLE>")
    [ours], _ = shown_by_the_reader(body)
    assert not reading(body, [ours]).differs
    behind = "Oil" if title.endswith("Oil") else "of oil"
    assert reading(body, [ours._replace(heading=behind)]).extra


@pytest.mark.parametrize("heading", ["", "Coal"])
def test_words_behind_a_roman_number_in_a_title(heading: str) -> None:
    under = f"<STI.ART>{heading}</STI.ART>" if heading else ""
    body = consolidation(
        f'<ARTICLE IDENTIFIER="004"><TI.ART>Article IV Oil</TI.ART>{under}'
        f"{alinea('Gas is one.')}</ARTICLE>"
    )
    [ours], _ = shown_by_the_reader(body)
    assert ours.heading == f"Oil {heading}".strip()
    assert not reading(body, [ours]).differs
    assert reading(body, [ours._replace(heading=f"IV {ours.heading}")]).differs


@pytest.mark.parametrize(
    ("title", "heading"),
    [
        ("Article 7 CIVIL", "CIVIL"),
        ("Article 7 MIX", "MIX"),
        ("Article 7 - IV", "IV"),
        ("Article 7 Policies", "Policies"),
        ("Article I MIX", "MIX"),
    ],
)
def test_a_word_of_a_title_that_looks_like_a_number(title: str, heading: str) -> None:
    for text in ("Gas is one.", f"{heading} is one."):
        body = consolidation(
            f'<ARTICLE IDENTIFIER="007"><TI.ART>{title}</TI.ART>{alinea(text)}</ARTICLE>'
        )
        assert not reading(body, [Shown("art_7", "7", heading, text)]).differs


# a real minus, and dashes that the reader does not take for the one behind the number
@pytest.mark.parametrize("sign", ["\u2212", "\u2212 ", "< ", "\u00b1", "\u2010 ", "\u2015 "])
def test_a_sign_between_the_number_and_the_words_of_a_title(sign: str) -> None:
    body = consolidation(
        f'<ARTICLE IDENTIFIER="007"><TI.ART>{escape(f"Article 7 {sign}5 °C rule")}</TI.ART>'
        f"{alinea('Gas.')}</ARTICLE>"
    )
    [ours], _ = shown_by_the_reader(body)
    assert ours.heading == f"{sign}5 °C rule"
    assert not reading(body, [ours]).differs
    assert reading(body, [ours._replace(heading="5 °C rule")]).kinds == {"signs": 1}


def test_a_title_that_is_a_sentence_and_loses_a_sign() -> None:
    title = "In Article 7 on oil < 5:"
    body = consolidation(
        f'<ARTICLE IDENTIFIER="007"><TI.ART>{escape(title)}</TI.ART>{alinea("Gas.")}</ARTICLE>'
    )
    [ours], _ = shown_by_the_reader(body)
    assert ours.heading == title
    assert not reading(body, [ours]).differs
    assert reading(body, [ours._replace(heading="In Article 7 on oil 5:")]).kinds == {"signs": 1}
    body = consolidation(  # its text begins with the same words, and has the sign
        f'<ARTICLE IDENTIFIER="007"><TI.ART>{escape(title)}</TI.ART>'
        f"{alinea(escape(f'{title} gas.'))}</ARTICLE>"
    )
    [ours], _ = shown_by_the_reader(body)
    assert not reading(body, [ours]).differs
    assert reading(body, [ours._replace(heading="In Article 7 on oil 5:")]).kinds == {"signs": 1}


def test_a_title_that_is_a_sentence_is_the_heading_as_a_whole() -> None:
    """Commission notice C/2026/3084 has one, in German and Dutch."""
    title = "In Article 7 on oil the following is laid down:"
    body = consolidation(
        f'<ARTICLE IDENTIFIER="007"><TI.ART>{title}</TI.ART>{alinea("Gas is one.")}</ARTICLE>'
    )
    [ours], _ = shown_by_the_reader(body)
    assert ours.heading == title
    begins = f"{title}\nGas is one."
    for text in (ours.text, begins):
        assert not reading(body, [ours._replace(text=text)]).differs
    for cut in ("Article 7 on oil the following is laid down:", title[:-6]):
        assert reading(body, [ours._replace(heading=cut, text=begins)]).differs


def test_a_sign_that_is_lost_in_a_heading() -> None:
    """Also when the article's text begins with that heading."""
    for more in ("Gas is one.", "Oil < 5 % is a fuel."):
        body = consolidation(
            article(
                1,
                f"<STI.ART>Oil &lt; 5 %</STI.ART>{alinea(more)}".replace(
                    "Oil < 5 % is", "Oil &lt; 5 % is"
                ),
            )
        )
        [ours], _ = shown_by_the_reader(body)
        assert ours.heading == "Oil < 5 %"
        assert not reading(body, [ours]).differs
        for lost in ("Oil 5 %", "Oil < 5"):
            assert reading(body, [ours._replace(heading=lost)]).kinds == {"signs": 1}, more


def test_a_heading_of_a_recital() -> None:
    body = consolidation(_recital("<NP><NO.P>(1)</NO.P><TXT>Oil is a fuel.</TXT></NP>"))
    [ours], _ = shown_by_the_reader(body)
    assert not reading(body, [ours]).differs
    assert reading(body, [ours._replace(heading="Oil is")]).kinds == {"extra": 5}


def test_a_recital_of_which_we_show_a_part_of_the_number() -> None:
    """The reader takes the number up to the first word in italics: counted, and no alarm."""
    label = '<NO.P>(27 <HT TYPE="ITALIC">bis</HT>)</NO.P>'
    body = consolidation(f"<CONSID><NP>{label}<TXT>Oil.</TXT></NP></CONSID>")
    shown, _ = shown_by_the_reader(body)
    assert shown[0].number == "27"
    found = reading(body, shown)
    assert (found.kinds, found.other_number) == ({}, 1)
    assert found.sample["other_number"] == "rct_27 has the number 27, the file has (27 bis)"
    assert reading(body, [shown[0]._replace(number="2", path="rct_2")]).kinds == {"order": 1}


def test_an_annex_that_is_only_a_title_in_place_of_a_deleted_one() -> None:
    title = "<TITLE><TI><P>ANNEX I</P></TI><STI><P>Vessels</P></STI></TITLE>"
    again = marked(annex("I", "<P>Oil.</P>")) + marked(
        f"<CONS.ANNEX>{title}</CONS.ANNEX>", "INSERTED", step=2
    )
    body = consolidation(article(1, alinea("Coal.")), again)
    shown, deleted = shown_by_the_reader(body)
    assert [unit.path for unit in shown] == ["art_1", "anx_I"] and not deleted
    assert not reading(body, shown).differs
    assert reading(body, shown[:1]).differs


@pytest.mark.parametrize("number", ["Vessels", "of", "4", "I"])
def test_a_word_of_its_title_is_no_number_of_an_annex(number: str) -> None:
    body = _annex_called("ANNEX III Vessels of 4 parties")
    shown, _ = shown_by_the_reader(body)
    ours = [*shown[:-1], shown[-1]._replace(number=number, path=f"anx_{number}")]
    assert reading(body, ours).order >= 1


@pytest.mark.parametrize(
    ("table", "says"),
    [
        ('<TBL><CORPUS><ROW><CELL COL="201">x</CELL></ROW></CORPUS></TBL>', "200 columns"),
        ("<TBL><CORPUS><ROW><CELL>" * 11 + "x" + "</CELL></ROW></CORPUS></TBL>" * 11, "inside"),
        ('<TBL><CORPUS><ROW><CELL COL="200"/></ROW></CORPUS></TBL>' * 6, "cells"),
    ],
)
def test_a_table_that_would_fill_the_memory(
    monkeypatch: pytest.MonkeyPatch, table: str, says: str
) -> None:
    monkeypatch.setattr(second_reading, "MAX_CELLS", 1_000)
    with pytest.raises(second_reading.SecondReadingError, match=says):
        read_again(consolidation(article(1, table)), [], [])


def test_a_deletion_without_an_end() -> None:
    begin = '<?CLG.MDFO ID="O001001M000001" ACTION="DELETED" ACTIVE.DOC="32025D1096"?>'
    with pytest.raises(second_reading.SecondReadingError, match="has no end"):
        read_again(consolidation(article(1, begin + alinea("Oil."))), [], [])


def test_a_file_with_a_doctype() -> None:
    """An entity could stand for more text than the memory holds."""
    text = "<!DOCTYPE ACT [<!ENTITY a 'Oil'>]><ACT><P>&a;</P></ACT>"
    with pytest.raises(second_reading.SecondReadingError, match="DOCTYPE"):
        read_again(_act({"a.xml": text}), [], [])


@pytest.mark.parametrize(
    ("limit", "most", "says"),
    [
        ("MAX_FILES", 1, "1 files"),
        ("MAX_ELEMENTS", 5, "5 elements"),
        ("MAX_CHANGES", 2, "2 changes"),
        ("MAX_BYTES", 5_000, "5000 bytes of XML"),
    ],
)
def test_the_most_that_it_reads(
    monkeypatch: pytest.MonkeyPatch, limit: str, most: int, says: str
) -> None:
    inside = marked(marked(marked(alinea("x" * 6_000), "INSERTED"), "INSERTED"), "INSERTED")
    body = consolidation(article(1, inside))
    assert read_again(body, [], []) is not None
    monkeypatch.setattr(second_reading, limit, most)
    with pytest.raises(
        second_reading.SecondReadingError, match=f"more than {says}( |$)(?!with the files)"
    ):
        read_again(body, [], [])


def test_a_zip_that_is_packed_in_another_way_or_broken() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_LZMA) as archive:
        archive.writestr("a.xml", "<ACT><P>Oil.</P></ACT>")
    with pytest.raises(second_reading.SecondReadingError, match="compressed in a way"):
        read_again(buffer.getvalue(), [], [])
    with pytest.raises(second_reading.SecondReadingError, match="ZIP cannot be read"):
        read_again(b"PK\x03\x04 and no more", [], [])


def test_a_document_that_takes_too_long(monkeypatch: pytest.MonkeyPatch) -> None:
    body = consolidation(article(1, TABLE))
    files = {"CL.xml": zipfile.ZipFile(io.BytesIO(body)).read("CL.xml")}
    names = second_reading._Names(files, math.inf)
    file = second_reading._File(files, names, math.inf)
    file.read("CL.xml", is_annex=False)
    file._until = 0.0
    with pytest.raises(second_reading.SecondReadingError, match="30 seconds"):
        second_reading._lost_rows(file, [])
    monkeypatch.setattr(second_reading, "MAX_SECONDS", -1.0)
    with pytest.raises(second_reading.SecondReadingError, match="seconds"):
        read_again(body, [], [])


def test_only_so_many_unknown_names_are_kept() -> None:
    names = "".join(f"<OIL{n}/>" for n in range(1_200))
    assert len(second_reading.unknown_names(consolidation(names))) == second_reading.MAX_UNKNOWN


def test_a_zip_whose_xml_is_no_text_is_no_pass() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("CL.xml", "<!-- <x> --><CONS.ACT>Oil</CONS.ACT>")
    with pytest.raises(second_reading.SecondReadingError, match="none of its 1 XML files"):
        read_again(buffer.getvalue(), [], [])


def test_the_articles_of_an_agreement_in_an_annex_are_not_ours() -> None:
    inside = article(1, alinea("The Parties agree on the price of oil."))
    body = consolidation(article(1, alinea("The agreement is approved.")), annex("I", inside))
    assert not reading(body).differs


def test_an_annex_that_is_only_a_title() -> None:
    title = "<TITLE><TI><P>ANNEX I</P><P>Vessels of the parties</P></TI></TITLE>"
    annexed = f"<CONS.ANNEX>{title}<CONTENTS/></CONS.ANNEX>"
    assert not reading(consolidation(article(1, alinea("Oil.")), annexed)).differs


def test_our_own_line_for_a_deleted_article_is_no_text() -> None:
    body = consolidation(article(1, alinea("Oil.")) + marked(article(2, alinea("Gas."))))
    shown, deleted = shown_by_the_reader(body)
    assert deleted == {"art_2"}
    assert not reading(body, shown, sorted(deleted)).differs
    assert reading(body, shown).extra > 0  # the paths say which lines are ours


def test_a_text_that_a_later_act_put_in_place_of_a_deleted_one() -> None:
    body = consolidation(
        article(1, marked(marked(alinea("New."), "INSERTED", step=2) + alinea("Old.")))
    )
    assert not reading(body).differs


def test_a_figure_too_many_is_not_taken_for_a_title() -> None:
    """The title of an article has figures too, and we show it as a number."""
    body = consolidation(article(10, alinea("At most 10 tonnes.")) + article(11, alinea("Oil.")))
    shown, _ = shown_by_the_reader(body)
    assert not reading(body, shown).differs
    assert reading(body, changed(shown, "10 tonnes", "110 tonnes")).extra == 1


def test_a_figure_too_many_in_an_act_that_quotes_an_article() -> None:
    quoted = "<QUOT.S><ARTICLE><TI.ART>Article 1</TI.ART><P>Oil.</P></ARTICLE></QUOT.S>"
    body = consolidation(article(1, alinea("Replaced by:") + quoted + alinea("At most 10 tonnes.")))
    shown, _ = shown_by_the_reader(body)
    assert "Article 1" in shown[0].text
    assert reading(body, changed(shown, "10 tonnes", "110 tonnes")).extra == 1


def test_the_title_of_an_article_that_we_do_show() -> None:
    inside = article(1, alinea("The Parties agree on the price of oil."))
    body = consolidation(article(1, alinea("The agreement is approved.")), annex("I", inside))
    shown, _ = shown_by_the_reader(body)
    assert any("Article 1" in unit.text for unit in shown)
    assert not reading(body, shown).differs


# --- the lines of what a later act deleted --------------------------------------------- #

LINE = "Deleted by Council Decision (CFSP) 2025/1096"


def named_act(celex: str, title: str) -> str:
    """How a file names an act that changed the law."""
    data = f"<NO.CELEX>{celex}</NO.CELEX><TITLE><TI><P>{title}</P></TI></TITLE>"
    return f"<GR.MOD.ACT><MOD.ACT><BIB.DATA>{data}</BIB.DATA></MOD.ACT></GR.MOD.ACT>"


ACTS = named_act("32025D1096", "Council Decision (CFSP) 2025/1096 of 27 May 2025 on oil") + (
    named_act("32026D0007", "Council Decision (CFSP) 2026/7 of 3 May 2026 on oil")
)


def by_another(inside: str, step: int = 2) -> str:
    return marked(inside, step=step, act="32026D0007")


def _gone() -> tuple[bytes, list[Shown], list[str]]:
    """Article 2 is deleted, and Annex II: the file, what we show of it, and the paths."""
    terms = article(1, alinea("Oil.")) + marked(article(2, alinea("Gas."))) + article(3, "<P>x</P>")
    body = consolidation(ACTS + terms, annex("I", "<P>Coal.</P>") + marked(annex("II", "<P>y</P>")))
    shown, deleted = shown_by_the_reader(body)
    assert [unit.text for unit in shown if unit.path in deleted] == [LINE, LINE]
    assert not reading(body, shown, sorted(deleted)).differs
    return body, shown, sorted(deleted)


@pytest.mark.parametrize(
    "wrong",
    [
        LINE.replace("1096", "1097"),
        LINE.replace("1096", "109"),
        LINE.replace("Council Decision", "Commission Decision"),
        LINE.replace("(CFSP) ", ""),
        LINE.replace("Deleted", "Replaced"),
        LINE.replace("Deleted", "Geschrapt"),
        LINE.replace("Deleted by", "Geschrapt bij"),
        "Deleted by Council Decision (CFSP) 2026/7",  # it is in the file, but took nothing away
        "Deleted by Council Decision (CFSP)",
        "Deleted by 32026D0007",
        "Deleted",
        f"{LINE}\nGas.",
        f"Gas.\n{LINE}",
        f"{LINE} of 27 May 2025 on oil Gas.",
        "Gas.",
        "",
    ],
)
@pytest.mark.parametrize("path", ["art_2", "anx_II"])
def test_a_wrong_line_for_what_is_deleted(path: str, wrong: str) -> None:
    body, shown, deleted = _gone()
    ours = [u._replace(text=wrong) if u.path == path else u for u in shown]
    found = reading(body, ours, deleted)
    assert set(found.kinds) == {"deleted"}
    assert found.deleted == 1
    assert found.sample["deleted"].startswith(f"{path}: ")
    assert "32025D1096" in found.sample["deleted"]


def test_the_celex_number_says_which_act_it_was() -> None:
    body, shown, deleted = _gone()
    ours = [u._replace(text="Deleted by 32025D1096") if u.path == "art_2" else u for u in shown]
    assert not reading(body, ours, deleted).differs


@pytest.mark.parametrize("path", ["art_2", "anx_II"])
def test_a_line_that_is_left_out(path: str) -> None:
    body, shown, deleted = _gone()
    found = reading(body, [u for u in shown if u.path != path], deleted)
    assert found.kinds == {"deleted": 1}
    assert "we do not show" in found.sample["deleted"]


def test_a_line_for_an_article_that_nobody_deleted() -> None:
    body, shown, deleted = _gone()
    more = [*shown, Shown("art_4", "4", None, LINE)]
    found = reading(body, more, [*deleted, "art_4"])
    assert found.kinds == {"deleted": 1}
    assert found.sample["deleted"].startswith("art_4: ")


@pytest.mark.parametrize(("number", "path"), [("22", "art_22"), ("3", "art_3@2"), ("2", "art_22")])
def test_a_line_under_another_number(number: str, path: str) -> None:
    body, shown, deleted = _gone()
    ours = [u._replace(number=number, path=path) if u.path == "art_2" else u for u in shown]
    assert reading(body, ours, [path, "anx_II"]).differs
    assert deleted == ["anx_II", "art_2"]


def test_two_lines_that_changed_places() -> None:
    terms = marked(article(1, alinea("Oil."))) + by_another(article(2, alinea("Gas.")))
    body = consolidation(ACTS + terms + article(3, alinea("Coal.")))
    shown, deleted = shown_by_the_reader(body)
    first, second = shown[0].text, shown[1].text
    assert (first, second) == (LINE, "Deleted by Council Decision (CFSP) 2026/7")
    assert not reading(body, shown, sorted(deleted)).differs
    ours = [shown[0]._replace(text=second), shown[1]._replace(text=first), shown[2]]
    assert reading(body, ours, sorted(deleted)).deleted == 2
    assert reading(body, [shown[1], shown[0], shown[2]], sorted(deleted)).order == 1


def test_an_article_that_went_in_pieces_went_with_the_last() -> None:
    title = "<STI.ART>Fuels</STI.ART>"
    pieces = marked(alinea("Gas."), step=1) + by_another(alinea("Peat."), step=2)
    body = consolidation(ACTS + article(1, alinea("Oil.")) + article(2, title + pieces))
    shown, deleted = shown_by_the_reader(body)
    assert shown[1] == Shown("art_2", "2", "Fuels", "Deleted by Council Decision (CFSP) 2026/7")
    assert not reading(body, shown, sorted(deleted)).differs
    assert reading(body, [shown[0], shown[1]._replace(text=LINE)], sorted(deleted)).deleted == 1


@pytest.mark.parametrize(
    ("celex", "title", "line"),
    [
        ("32025R1096", "Regulation (EC) No 1096/2025", "Deleted by Regulation (EC) No 1096/202"),
        ("22025A1096", "Protocol to Decision 2013/7", "Deleted by Protocol to Decision 2013/7"),
        ("32026D0041", "Decision No 225/2025 [2026/42]", "Deleted by Decision No 225/2025"),
    ],
)
def test_a_line_that_names_another_act_or_a_piece_of_its_number(
    celex: str, title: str, line: str
) -> None:
    gone = marked(article(2, alinea("Gas.")), act=celex)
    body = consolidation(named_act(celex, title) + article(1, alinea("Oil.")) + gone)
    shown, deleted = shown_by_the_reader(body)
    assert shown[1].text != line
    assert not reading(body, shown, sorted(deleted)).differs
    assert reading(body, [shown[0], shown[1]._replace(text=line)], sorted(deleted)).deleted == 1


def test_a_title_that_went_later_says_nothing_of_the_text() -> None:
    inside = by_another("<STI.ART>Fuels</STI.ART>") + marked(alinea("Gas."), step=1)
    body = consolidation(ACTS + article(1, alinea("Oil.")) + article(2, inside))
    shown, deleted = shown_by_the_reader(body)
    assert shown[1] == Shown("art_2", "2", None, LINE)
    assert not reading(body, shown, sorted(deleted)).differs


def test_the_title_of_a_deleted_article_is_compared() -> None:
    inside = "<STI.ART>Fuels</STI.ART>" + marked(alinea("Gas."))
    body = consolidation(ACTS + article(1, alinea("Oil.")) + article(2, inside))
    shown, deleted = shown_by_the_reader(body)
    assert shown[1] == Shown("art_2", "2", "Fuels", LINE)
    assert not reading(body, shown, sorted(deleted)).differs
    for heading in (None, "Fuel", "Old fuels"):
        ours = [shown[0], shown[1]._replace(heading=heading)]
        assert reading(body, ours, sorted(deleted)).differs


def test_a_deleted_article_without_a_hidden_number() -> None:
    gone = marked(f"<ARTICLE><TI.ART>Article 2</TI.ART>{alinea('Gas.')}</ARTICLE>")
    recital = "<CONSID><NP><NO.P>(4)</NO.P><TXT>Oil is a fuel.</TXT></NP></CONSID>"
    body = consolidation(ACTS + marked(recital) + article(1, alinea("Oil.")) + gone)
    shown, deleted = shown_by_the_reader(body)
    assert deleted == {"rct_4", "art_2"}
    assert not reading(body, shown, sorted(deleted)).differs
    for path in deleted:
        ours = [unit for unit in shown if unit.path != path]
        assert reading(body, ours, sorted(deleted)).kinds == {"deleted": 1}


NEW = alinea("New.")


@pytest.mark.parametrize(
    ("inside", "is_new"),
    [
        (marked(NEW, "INSERTED", step=3), True),
        (marked(NEW, "INSERTED", step=2), False),  # in the same step, by the same act
        (marked(NEW, "INSERTED", step=1), False),
        (marked(NEW, "INSERTED", step=3, act="32099R0001R(01)"), False),  # of an unknown act
        (
            f"<ALINEA>{marked('New.', 'REPLACED', step=3)}</ALINEA>",
            False,
        ),  # deeper than the deletion
    ],
)
def test_what_puts_a_text_in_the_place_of_a_deleted_one(inside: str, is_new: bool) -> None:
    gone = marked(inside + alinea("Old."), step=2)
    body = consolidation(ACTS + article(1, alinea("Oil.") + gone))
    shown, deleted = shown_by_the_reader(body)
    assert not deleted
    assert ("New." in shown[0].text, "Old." in shown[0].text) == (is_new, False)
    assert not reading(body, shown).differs
    other = "Oil." if is_new else "Oil.\nNew."
    assert reading(body, [shown[0]._replace(text=other)]).differs


def test_a_note_in_a_deletion_that_the_text_still_refers_to() -> None:
    note = '<NOTE NOTE.ID="E0001"><P>Of the port.</P></NOTE>'
    refers = '<NOTE NOTE.REF="E0001"/>'
    body = consolidation(article(1, marked(alinea(f"Gas{note}.")) + alinea(f"Oil{refers}.")))
    shown, _ = shown_by_the_reader(body)
    assert "Gas" not in shown[0].text and "Of the port." in shown[0].text
    assert not reading(body, shown).differs
    assert reading(body, [shown[0]._replace(text="Oil.")]).missing > 0


def test_what_was_deleted_twice_went_the_first_time() -> None:
    inside = by_another(marked(alinea("Gas."), step=1), step=2)
    body = consolidation(ACTS + article(1, alinea("Oil.")) + article(2, inside))
    shown, deleted = shown_by_the_reader(body)
    assert shown[1].text == LINE
    assert not reading(body, shown, sorted(deleted)).differs


def test_a_number_that_was_used_again() -> None:
    """Only the new article is shown, and not the old one's line."""
    again = marked(article(2, alinea("Gas."))) + marked(
        article(2, alinea("Peat.")), "INSERTED", step=2
    )
    body = consolidation(ACTS + article(1, alinea("Oil.")) + again)
    shown, deleted = shown_by_the_reader(body)
    assert [unit.path for unit in shown] == ["art_1", "art_2"]
    assert not deleted
    assert not reading(body).differs
    both = [shown[0], Shown("art_2", "2", None, LINE), shown[1]._replace(path="art_2@2")]
    assert not reading(body, both, ["art_2"]).missing


def test_a_number_that_was_given_to_the_next_annex() -> None:
    """Annex 2 is deleted, and what was Annex 3 is called so since."""
    title = marked("<TITLE><TI><P>ANNEX 2</P></TI></TITLE>", "REPLACED")
    annexes = marked(annex("2", "<P>Gas.</P>")) + f"<CONS.ANNEX>{title}<P>Peat.</P></CONS.ANNEX>"
    body = consolidation(ACTS + article(1, alinea("Oil.")), annex("1", "<P>Coal.</P>") + annexes)
    shown, deleted = shown_by_the_reader(body)
    assert [unit.path for unit in shown] == ["art_1", "anx_1", "anx_2"]
    assert not deleted
    assert not reading(body, shown).differs


def test_a_deleted_annex_whose_number_is_used_beside_it() -> None:
    """Nobody gave the other one that number later, so the line has to be there."""
    annexes = marked(annex("2", "<P>Gas.</P>")) + annex("2", "<P>Peat.</P>")
    body = consolidation(ACTS + article(1, alinea("Oil.")), annexes)
    shown, deleted = shown_by_the_reader(body)
    assert len(shown) == 3 and len(deleted) == 1
    assert not reading(body, shown, sorted(deleted)).differs
    without = [unit for unit in shown if unit.path not in deleted]
    assert reading(body, without, []).deleted == 1


def test_a_number_that_was_deleted_twice_has_the_last_act() -> None:
    again = marked(article(2, alinea("Gas."))) + marked(
        by_another(article(2, alinea("Peat.")), step=3), "INSERTED", step=2
    )
    body = consolidation(ACTS + article(1, alinea("Oil.")) + again)
    shown, deleted = shown_by_the_reader(body)
    assert [unit.path for unit in shown] == ["art_1", "art_2"]
    assert shown[1].text == "Deleted by Council Decision (CFSP) 2026/7"
    assert not reading(body, shown, sorted(deleted)).differs
    assert reading(body, [shown[0], shown[1]._replace(text=LINE)], sorted(deleted)).deleted == 1


@pytest.mark.parametrize(
    ("language", "celex", "title", "line"),
    [
        (
            "NL",
            "32024O2798",
            "Richtsnoer (EU) 2024/2798 van",
            "Geschrapt bij Richtsnoer (EU) 2024/2798",
        ),
        ("DE", "22010A0428(01)", "Abkommen über Öl", "Gestrichen durch 22010A0428(01)"),
        (
            "EN",
            "32015R2446R(01)",
            "Corrigendum to Regulation (EU) 2015/2446 of",
            "Deleted by Corrigendum to Regulation (EU) 2015/2446",
        ),
        ("FR", "32024L0869", "Directive (UE) 2024/869 du", "Supprimé par directive (UE) 2024/869"),
        ("SV", "32024L0869", "Direktiv (EU) 2024/869 av", "Deleted by Direktiv (EU) 2024/869"),
        (
            "EN",
            "32020R0851",
            'Regulation (EU) 2020/851<HT TYPE="UC">of</HT> 18 June',
            "Deleted by Regulation (EU) 2020/851",
        ),
        ("EN", "32026D0041", "Decision No 225/2025 [2026/41]", "Deleted by Decision No 225/2025"),
        (
            "EN",
            "32025R1096",
            "Regulation (EC) No 1096/2025",
            "Deleted by Regulation (EC) No 1096/2025",
        ),
        ("EN", "", "", "Deleted"),
    ],
)
def test_the_line_in_each_language(language: str, celex: str, title: str, line: str) -> None:
    acts = named_act(celex, title) if celex else ""
    gone = marked(article(2, alinea("Gas.")), act=celex)
    body = consolidation(acts + article(1, alinea("Oil.")) + gone, language=language)
    shown, deleted = shown_by_the_reader(body)
    assert shown[1].text == line
    assert not reading(body, shown, sorted(deleted)).differs
    ours = [shown[0], shown[1]._replace(text=f"{line} 9")]
    assert reading(body, ours, sorted(deleted)).deleted == 1


# --- where to look -------------------------------------------------------------------- #

BAN = "The sale of oil in the port shall not apply to ships that carry less than 100 tonnes."


def _sample(ours: str, kind: str, terms: str = "") -> str:
    """What is said of a text that shows `ours` for the sentence `BAN`."""
    before, after = alinea("Gas may be sold on Monday."), alinea("Coal may be sold on Friday.")
    note = '<NOTE NOTE.ID="E0001"><P>As it stood in another law, not here: 0.</P></NOTE>'
    first = article(1, alinea(f"Nothing of this is new{note} for anyone in the port."))
    body = consolidation(first + article(2, before + (terms or alinea(BAN)) + after))
    shown, _ = shown_by_the_reader(body)
    found = reading(body, changed(shown, BAN, ours))
    assert set(found.kinds) == {kind}
    return found.sample[kind]


def test_a_dropped_word_is_shown_with_the_words_around_it() -> None:
    assert _sample(BAN.replace("not ", ""), "missing") == (
        "art_2: the file has “…of oil in the port shall [not] apply to ships that carry…”, "
        "we show “…of oil in the port shall []apply to ships that carry…”"
    )


def test_a_dropped_word_with_marks_of_its_own() -> None:
    """No piece of the file is the sentence: its word stands in an element."""
    terms = alinea(BAN.replace("not", "<HT TYPE='BOLD'>not</HT>"))
    said = _sample(BAN.replace("not ", ""), "missing", terms)
    assert said.startswith("art_2: the file has “…of oil in the port shall [not] apply")


def test_a_figure_too_many() -> None:
    said = _sample(BAN.replace("100", "1000"), "extra")
    assert said.startswith("art_2: the file has “…")
    assert "less than 100 []tonnes" in said and "less than [1000] tonnes" in said


def test_a_dropped_paragraph_stands_between_its_neighbours() -> None:
    said = _sample("", "missing")
    assert said.startswith(f"art_2: the file has “Gas may be sold on Monday. [{BAN[:20]}")
    assert said.endswith("we show “Gas may be sold on Monday. []Coal may be sold on Friday.”")


def test_a_short_paragraph_that_is_dropped() -> None:
    body = consolidation(article(1, alinea("Oil is a fuel.") + alinea("Nil.") + alinea("Gas too.")))
    shown, _ = shown_by_the_reader(body)
    said = reading(body, changed(shown, "Nil.", "")).sample["missing"]
    assert said.startswith("art_1: ") and "[Nil]" in said


def test_a_paragraph_at_the_end_of_an_article() -> None:
    first, second = alinea("Oil is a fuel.") + alinea("Gas is a fuel as well."), alinea("Coal too.")
    body = consolidation(article(1, first) + article(2, second))
    shown, _ = shown_by_the_reader(body)
    said = reading(body, changed(shown, "Gas is a fuel as well.", "")).sample["missing"]
    assert said.startswith("art_1: the file has “Oil is a fuel. [Gas is a fuel as well].”")


def test_the_longest_text_that_is_gone_comes_first() -> None:
    gone = "This paragraph is about the price of oil in every port."
    body = consolidation(article(1, "<PARAG><NO.PARAG>1.</NO.PARAG>" + alinea(gone) + "</PARAG>"))
    shown, _ = shown_by_the_reader(body)
    said = reading(body, [shown[0]._replace(text="Oil.")]).sample["missing"]
    assert "This paragraph is about" in said


def test_a_place_that_cannot_be_found_gives_the_letters() -> None:
    body = consolidation(article(1, alinea("Oil.")))
    assert reading(body, []).sample["missing"]
    more = [Shown("art_1", "1", None, "Oil."), Shown("art_2", None, "zz", "")]
    assert "zz" in reading(body, more).sample["extra"]


def test_a_row_that_is_not_ours_is_shown_beside_our_line() -> None:
    body = consolidation(article(1, TABLE))
    shown, _ = shown_by_the_reader(body)
    row = next(line for unit in shown for line in unit.text.split("\n") if "Oil" in line)
    said = reading(body, changed(shown, row, "Oil | 12")).sample["rows"]
    assert said == "art_1: the file has “Oil |  | 12”, we show “Oil | 12”"


# --- figures, signs and the order ------------------------------------------------------ #


@pytest.mark.parametrize(
    ("text", "wrong", "kind"),
    [
        ("At most 12,5 tonnes.", "At most 125 tonnes.", "signs"),
        ("At most 12,5 tonnes.", "At most 12.5 tonnes.", "signs"),
        ("At most 12 tonnes.", "At most 21 tonnes.", "order"),
        ("Between -5 and 10 degrees.", "Between 5 and 10 degrees.", "signs"),
        ("Between (-5) and 10 degrees.", "Between (5) and 10 degrees.", "signs"),
        ("More than 5 % of oil.", "More than 5 of oil.", "signs"),
        ("If x ≤ y, oil.", "If x ≥ y, oil.", "signs"),
        ("From 5 to 10 tonnes.", "From 10 to 5 tonnes.", "order"),
        ("Oil and gas.", "gas and Oil.", "order"),
        ("5 10", "510", "signs"),
        ("If x ≠ y, oil.", "If x = y, oil.", "signs"),
        ("If x ≠ y, oil.", "If x y, oil.", "signs"),
        ("About ≈ y, oil.", "About y, oil.", "signs"),
        ("At √x, oil.", "At x, oil.", "signs"),
        ("At € 5 a litre.", "At 5 a litre.", "signs"),
        ("At £ 5 a litre.", "At € 5 a litre.", "signs"),
        ("At 5 $ a litre.", "At 5 a litre.", "signs"),
        ("At 5 ¥ a litre.", "At 5 a litre.", "signs"),
        ("In mg/kg of oil.", "In mg kg of oil.", "signs"),
        ("On 01/02 or 12:30.", "On 01/02 or 12.30.", "signs"),
        ("On 01/02 or 12:30.", "On 01.02 or 12:30.", "signs"),
        ("More than 5 % of oil.", "More than 5 ‰ of oil.", "signs"),
        ("At 5 ° or more.", "At 5 or more.", "signs"),
        ("At ± 5 or more.", "At 5 or more.", "signs"),
        ("More than 5 ‰ of oil.", "More than 5 of oil.", "signs"),
        ("Take 6 ÷ x of oil.", "Take 6 x of oil.", "signs"),
        ("Take 6 \u00d7 x of oil.", "Take 6 x of oil.", "signs"),
        ("Take x + y of oil.", "Take x y of oil.", "signs"),
        ("At £ 5 a litre.", "At 5 a litre.", "signs"),
        ("At 12:30 or later.", "At 12 30 or later.", "signs"),
        ("From -€ 5 to € 5.", "From € 5 to € 5.", "signs"),
        ("At most 1440 \u2212 t of oil.", "At most 1440 t of oil.", "signs"),
        ("At 5-fold or more.", "At 5fold or more.", "signs"),
        ("At \u2212½ or more.", "At ½ or more.", "signs"),
        ("At ½-fold or more.", "At ½fold or more.", "signs"),
        ("At 5 \uf106 6 or more.", "At 5 6 or more.", "signs"),
        *((f"Take 6 {sign} x of oil.", "Take 6 x of oil.", "signs") for sign in OTHER_SIGNS),
        *((f"Oil {sign}, gas.", "Oil , gas.", "signs") for sign in OTHER_SIGNS),
    ],
)
def test_a_small_thing_that_is_wrong(text: str, wrong: str, kind: str) -> None:
    body = consolidation(article(1, alinea(escape(text))))
    assert not reading(body).differs
    shown, _ = shown_by_the_reader(body)
    found = reading(body, changed(shown, text, wrong))
    assert set(found.kinds) == {kind}
    assert found.sample[kind].startswith("art_1: the file has “")


def test_the_page_lists_the_signs_that_count() -> None:
    """`docs/health.md` §9 names each one: a person relies on it."""
    page = (Path(__file__).parents[3] / "docs" / "health.md").read_text(encoding="utf-8")
    section = page.partition("## 9. ")[2].partition("## 10. ")[0]
    listed = section.partition("and, everywhere, ")[2].partition("Any other sign")[0]
    ours = set(second_reading._ALWAYS)
    words = {"€": "euro", "£": "pound", "$": "dollar", "¥": "yen"}
    assert ours == set(re.findall(r"`(.)`", listed)) | words.keys()
    assert all(word in listed for word in words.values())


def _ht(kind: str, inside: str) -> str:
    return f'<HT TYPE="{kind}">{inside}</HT>'


@pytest.mark.parametrize(
    ("text", "shown", "differs"),
    [
        (f"At most 10{_ht('SUP', '7')} m.", "At most 107 m.", False),
        (f"At most 10{_ht('SUP', '7')} m.", "At most 10^7 m.", False),
        (f"At most 10{_ht('SUP', '7')} m.", "At most 10_7 m.", True),
        (f"At most 10{_ht('SUP', '7')} m.", "At most 10^8 m.", True),
        (f"At most 10{_ht('SUP', '-7')} m.", "At most 10^-7 m.", False),
        (f"At most 10{_ht('SUP', '-7')} m.", "At most 10^7 m.", True),
        (f"At 5 m{_ht('SUP', '2')} or 10{_ht('SUP', '7')}.", "At 5 m^2 or 10^7.", False),
        (f"At 5 m{_ht('SUP', '2')} or 10{_ht('SUP', '7')}.", "At 5 m^2 or 107.", True),
        (f"The H{_ht('SUB', '2')}O.", "The H2O.", False),
        (f"The H{_ht('SUB', '2')}O.", "The H_2O.", False),
        (f"The H{_ht('SUB', '2')}O.", "The H^2O.", True),
        ("At most 107 m.", "At most 10^7 m.", True),
    ],
)
def test_a_raised_or_lowered_figure(text: str, shown: str, differs: bool) -> None:
    """Where our text shows one as such, all of that text are compared."""
    body = consolidation(article(1, alinea(text)))
    assert reading(body, [Shown("art_1", "1", None, shown)]).differs is differs


def _table(*rows: Sequence[str]) -> str:
    cells = ("".join(f"<CELL>{cell}</CELL>" for cell in row) for row in rows)
    return f"<TBL><CORPUS>{''.join(f'<ROW>{row}</ROW>' for row in cells)}</CORPUS></TBL>"


@pytest.mark.parametrize("before", ["\u2014", "-", "", "x", "5"])
def test_a_minus_that_is_lost_in_a_table(before: str) -> None:
    """Also behind a cell with only a dash, that stands for nothing."""
    body = consolidation(article(1, _table(["Oil", before, "\u22125"], ["Gas", "1", "2"])))
    shown, _ = shown_by_the_reader(body)
    assert "| \u22125" in shown[0].text
    assert not reading(body, shown).differs
    assert reading(body, changed(shown, "\u22125", "5")).kinds == {"signs": 1}


@pytest.mark.parametrize(("code", "sign"), [("NE", "≠"), ("AP", "≈"), ("LE", "≤")])
def test_a_sign_that_the_file_has_as_a_code(code: str, sign: str) -> None:
    formula = f"<FORMULA><EXPR>x</EXPR><OP.CMP TYPE='{code}'/><EXPR>y</EXPR></FORMULA>"
    body = consolidation(article(1, f"<P>If {formula} then oil.</P>"))
    shown, _ = shown_by_the_reader(body)
    assert sign in shown[0].text
    assert not reading(body, shown).differs
    assert reading(body, changed(shown, sign, "=")).kinds == {"signs": 1}


def test_a_dash_of_another_kind_and_a_point_behind_a_word_say_the_same() -> None:
    body = consolidation(article(1, alinea("Oil, gas - and 5-10 tonnes at \u22125 degrees.")))
    shown, _ = shown_by_the_reader(body)
    same = "Oil gas \u2013 and 5\u201310 tonnes at -5 degrees"
    assert not reading(body, [shown[0]._replace(text=same)]).differs


def test_a_dash_that_begins_a_line_behind_a_figure_does_not_count() -> None:
    body = consolidation(article(1, alinea("At most 5") + alinea("- oil")))
    shown, _ = shown_by_the_reader(body)
    assert not reading(body, shown).differs
    assert not reading(body, changed(shown, "- oil", "oil")).differs


@pytest.mark.parametrize(
    ("text", "dash"),
    [
        (alinea("From 2005 \u2013"), " \u2013"),
        (alinea("From 2005 \u2013") + alinea("Oil."), " \u2013"),
        (alinea("From 2005 \u2013") + alinea("10 tonnes."), " \u2013"),
        (_table(["1994-", "oil"]), "-"),
        (_table(["1994-", "5"]), "-"),
    ],
)
def test_a_dash_behind_a_figure_at_the_end_of_a_line(text: str, dash: str) -> None:
    body = consolidation(article(1, text))
    shown, _ = shown_by_the_reader(body)
    assert not reading(body, shown).differs
    assert reading(body, changed(shown, dash, "")).kinds == {"signs": 1}


@pytest.mark.parametrize("behind", ["", alinea("5 tonnes.")])
def test_a_dash_behind_a_word_at_the_end_of_a_line_does_not_count(behind: str) -> None:
    body = consolidation(article(1, alinea("Oil \u2013") + behind))
    shown, _ = shown_by_the_reader(body)
    assert not reading(body, changed(shown, " \u2013", "")).differs


def test_a_line_that_ends_elsewhere_is_no_difference() -> None:
    body = consolidation(article(1, alinea("In the year 1994:") + alinea("1995 and later.")))
    for text in ("In the year 1994: 1995 and later.", "In the year 1994:\n1995 and\nlater."):
        assert not reading(body, [Shown("art_1", "1", None, text)]).differs


def test_two_rows_of_a_table_that_changed_places() -> None:
    rows = "".join(f"<ROW><CELL>Port {n}</CELL><CELL>{n}</CELL></ROW>" for n in "ABC")
    body = consolidation(article(1, f"<TBL><CORPUS>{rows}</CORPUS></TBL>"))
    shown, _ = shown_by_the_reader(body)
    lines = shown[0].text.split("\n")
    lines[0], lines[1] = lines[1], lines[0]
    assert reading(body, [shown[0]._replace(text="\n".join(lines))]).order == 1


# --- how the file writes it, and how we do ---------------------------------------------- #


def _agrees(terms: str, shows: str, annexes: str = "") -> None:
    """The reader shows this, and the second reading agrees with it."""
    body = consolidation(terms, annexes)
    shown, _ = shown_by_the_reader(body)
    assert shows in "\n".join(unit.text for unit in shown)
    found = reading(body)
    assert not found.differs, found


def _formula(inside: str) -> str:
    return article(1, f"<P>So <FORMULA><EXPR>y</EXPR><OP.CMP TYPE='EQ'/>{inside}</FORMULA></P>")


@pytest.mark.parametrize(
    ("inside", "shows"),
    [
        (
            "<FRACTION><DIVIDEND>1</DIVIDEND><DIVISOR>2</DIVISOR></FRACTION>",
            "1 / 2",
        ),
        ("<EXPR>x<EXPONENT>2</EXPONENT></EXPR>", "x^2"),
        ("<EXPR>x<IND>2</IND></EXPR>", "x_2"),
        ("<EXPR>3<OP.MATH TYPE='MINUS'/>2</EXPR>", "2"),
        ("<ROOT><EXPR>5</EXPR></ROOT>", "√"),
        ("<EXPR TYPE='BRACKET'>5<OP.MATH TYPE='PLUS'/>2</EXPR>", "("),
        ("<SUM><OVER>9</OVER><UNDER>1</UNDER></SUM><EXPR>x</EXPR>", "9"),
        ("<EXPR>x<IE/></EXPR>", "[IE]"),
        ("<EXPR>x<FUNCTION/></EXPR>", "f"),
        (
            "<OVERLINE><FUNCTION><OVER><IE/></OVER><UNDER><IE/></UNDER></FUNCTION></OVERLINE>",
            "overline(f)",
        ),
        ("<FUNCTION><OVER/><UNDER> </UNDER></FUNCTION><EXPR>5</EXPR>", "f"),
        ("<FUNCTION>x<UNDER>9</UNDER></FUNCTION>", "[FUNCTION] x [UNDER] 9"),
    ],
)
def test_a_formula(inside: str, shows: str) -> None:
    _agrees(_formula(inside), shows)


@pytest.mark.parametrize(("old", "new"), [("^2", "2"), ("_1", "1"), ("^2", "_2"), ("_1", "^1")])
def test_an_index_or_a_power_in_a_formula(old: str, new: str) -> None:
    power = "<EXPR>x<IND>1</IND></EXPR><OP.CMP TYPE='EQ'/><EXPR>y<EXPONENT>2</EXPONENT></EXPR>"
    body = consolidation(article(1, f"<P><FORMULA>{power}</FORMULA></P>"))
    shown, _ = shown_by_the_reader(body)
    assert not reading(body, shown).differs
    assert reading(body, changed(shown, old, new)).kinds == {"signs": 1}


def test_a_dash_above_a_letter_is_a_bar() -> None:
    formula = "<FORMULA><EXPR>x<IND LOC='OVER'>\u2014</IND></EXPR> is the mean</FORMULA>"
    body = consolidation(article(1, f"<P>{formula}</P>"))
    shown, _ = shown_by_the_reader(body)
    assert "overline(x)" in shown[0].text
    assert not reading(body, shown).differs
    assert reading(body, changed(shown, "overline(x)", "x")).missing > 0


def test_a_sign_that_we_show_by_its_name_is_counted() -> None:
    """Any sign, also one that nobody has seen in a formula. It is no difference, and not good."""
    for inside, count in (
        ("<IE/>", 1),
        ("<FUNCTION/>", 0),
        ("<FUNCTION><IE/></FUNCTION>", 2),
        ("<FUNCTION><OVER><IE/></OVER></FUNCTION>", 0),
        ("<FUNCTION><OVER><SUM/></OVER></FUNCTION>", 2),
        ("<TOC.HD>5</TOC.HD><OP.MATH TYPE='NEW'/>", 2),
        ("<EXPR TYPE='NEW'>5</EXPR>", 1),
    ):
        found = reading(consolidation(_formula(inside)))
        assert (found.kinds, found.by_name) == ({}, count), inside


def test_a_name_in_brackets_hides_nothing() -> None:
    """Only a sign that the file has in a formula goes by its name, and once for each."""
    body = consolidation(_formula("<OVER>5</OVER>"))
    shown, _ = shown_by_the_reader(body)
    assert "[OVER] 5" in shown[0].text
    for ours, kinds in (
        ("[OVER] [OVER] 5", {"extra"}),
        ("[UNDER] 5", {"extra"}),
        ("[OVER]", {"missing"}),
        ("[OVER 5]", {"extra"}),
    ):
        found = reading(body, changed(shown, "[OVER] 5", ours))
        assert set(found.kinds) == kinds, ours
    for name in ("P", "EXPR", "SUM"):  # these we always show as what they are: "[P]" is a unit
        plain = consolidation(article(1, "<P>in [P] <FORMULA><P><EXPR>x</EXPR></P></FORMULA></P>"))
        shown, _ = shown_by_the_reader(plain)
        assert reading(plain, changed(shown, "[P]", f"[{name}] [P]")).kinds.get("extra")


def _list(kind: str, *items: str) -> str:
    return f'<LIST TYPE="{kind}">{"".join(f"<ITEM>{item}</ITEM>" for item in items)}</LIST>'


@pytest.mark.parametrize(
    ("items", "shows"),
    [
        (_list("DASH", "<P>5 tonnes</P>", "<P>9 tonnes</P>"), "9 tonnes"),
        (_list("ARAB", "<NP><NO.P>1.</NO.P><TXT>5 tonnes</TXT></NP>"), "1. 5 tonnes"),
        (_list("DASH", "<NP><NO.P>1.</NO.P><TXT>5 tonnes</TXT></NP>"), "1. 5 tonnes"),
        (_list("DASH", "<P/>", "<P>5 tonnes</P>"), "5 tonnes"),
        (_list("ARAB", f"<NP><NO.P>1.</NO.P><TXT/><P>{TABLE}</P></NP>"), "Oil"),
    ],
)
def test_the_mark_or_the_number_of_an_item(items: str, shows: str) -> None:
    _agrees(article(1, alinea(f"<P>Oil:</P>{items}")), shows)


def test_a_number_of_an_item_that_is_deleted_leaves_the_mark() -> None:
    number = marked("<NO.P>8a.</NO.P>")
    items = _list("DASH", f"<NP>{number}<TXT>32018 R 0273</TXT></NP>")
    _agrees(article(1, alinea(f"<P>Oil: 10.</P>{items}")), "32018 R 0273")


NOTE = '<NOTE NOTE.ID="E0001"><P>{}</P></NOTE>'


def test_the_number_of_a_note_is_compared() -> None:
    text = alinea(f"Oil{NOTE.format('1 euro.')} and gas{NOTE.format('[…]')}.")
    body = consolidation(article(1, text))
    assert not reading(body).differs
    shown, _ = shown_by_the_reader(body)
    assert "note 1: 1 euro." in shown[0].text and "note 2: […]" in shown[0].text
    found = reading(body, changed(shown, "note 2: ", "note 3: "))
    assert found.sample["extra"].startswith("a note of art_1: ")


def _recital(inside: str) -> str:
    return f"<CONSID>{inside}</CONSID>"


@pytest.mark.parametrize(
    ("inside", "number"),
    [
        ("<P>Whereas oil is a fuel,</P>", None),
        ("<NP><NO.P>(8)</NO.P><TXT>Oil is a fuel.</TXT></NP>", "8"),
        ("<NP><NO.P>(8 bis)</NO.P><TXT>Oil is a fuel.</TXT></NP>", "8"),
        ("<P>Oil is a fuel:</P><P>1. Oil.</P>", None),
    ],
)
def test_the_number_of_a_recital(inside: str, number: str | None) -> None:
    body = consolidation(_recital(inside) + _recital("<P>Whereas gas is a fuel,</P>"))
    shown, _ = shown_by_the_reader(body)
    assert (shown[0].number or "").startswith(number or "")
    assert not reading(body).differs
    other = shown[0]._replace(number="7", path="rct_7")
    assert reading(body, [other, *shown[1:]]).order == 1


@pytest.mark.parametrize(
    ("label", "shown", "counts"),
    [
        ('<HT TYPE="BOLD"><HT TYPE="ITALIC">(14 bis)</HT></HT>', None, (0, 1)),
        ('(<HT TYPE="BOLD">2</HT>)', None, (0, 1)),
        ('(<HT TYPE="BOLD">2</HT>)', "2", (0, 0)),  # when the reader takes all of it
        ('(<HT TYPE="BOLD">2</HT>)', "3", (1, 0)),
        ('(27 <HT TYPE="ITALIC">bis</HT>)', None, (1, 0)),
        ('(27 <HT TYPE="ITALIC">bis</HT>)', "2", (1, 0)),
        ("(14 bis)", None, (1, 0)),
        ("(14 bis)", "14", (1, 0)),
    ],
)
def test_the_reader_takes_the_number_of_a_recital_up_to_its_first_piece_in_bold(
    label: str, shown: str | None, counts: tuple[int, int]
) -> None:
    body = consolidation(_recital(f"<NP><NO.P>{label}</NO.P><TXT>Oil is a fuel.</TXT></NP>"))
    text = shown_by_the_reader(body)[0][0].text
    ours = Shown(f"rct_{shown}" if shown else "rct@1", shown, None, text)
    found = reading(body, [ours])
    assert (found.order, found.other_number) == counts


@pytest.mark.parametrize(("tag", "sign"), [("SUM", "∑"), ("PRODUCT", "∏"), ("INTEGRAL", "∫")])
@pytest.mark.parametrize("limits", ["", "<OVER>9</OVER><UNDER>1</UNDER>"])
def test_the_sign_of_a_sum(tag: str, sign: str, limits: str) -> None:
    body = consolidation(_formula(f"<{tag}>{limits}</{tag}><EXPR>x</EXPR>"))
    shown, _ = shown_by_the_reader(body)
    assert sign in shown[0].text
    assert not reading(body, shown).differs
    assert reading(body, changed(shown, sign, "")).kinds == {"signs": 1}


def test_a_dash_between_a_figure_and_a_letter_in_a_formula() -> None:
    body = consolidation(_formula("<EXPR>1440<OP.MATH TYPE='MINUS'/>t<IND>H</IND></EXPR>"))
    shown, _ = shown_by_the_reader(body)
    assert "1440 \u2212 t_H" in shown[0].text
    assert not reading(body, shown).differs
    assert reading(body, changed(shown, "\u2212 ", "")).kinds == {"signs": 1}
    assert reading(body, changed(shown, "\u2212", "+")).kinds == {"signs": 1}


def test_a_sum_with_an_empty_limit() -> None:
    limits = "<SUM><OVER> </OVER><UNDER>i</UNDER></SUM><EXPR>x</EXPR>"
    body = consolidation(article(1, f"<P>Take <FORMULA>{limits}</FORMULA></P>"))
    shown, _ = shown_by_the_reader(body)
    assert "^" not in shown[0].text
    assert not reading(body, shown).differs
    assert reading(body, changed(shown, "_", "^")).kinds == {"signs": 1}


def test_the_number_of_an_annex_is_its_place_with_the_deleted_ones() -> None:
    annexes = marked(annex("I", "<P>Gas.</P>")) + annex("Ia", "<P>Oil.</P>")
    body = consolidation(article(1, alinea("Coal.")), annexes)
    shown, deleted = shown_by_the_reader(body)
    assert [unit.number for unit in shown if unit.path not in deleted] == ["1", "2"]
    assert not reading(body).differs
    wrong = [u._replace(number="3", path="anx_3") if u.number == "2" else u for u in shown]
    assert reading(body, wrong, sorted(deleted)).order == 1


def test_an_article_that_is_only_a_title() -> None:
    free = '<ARTICLE IDENTIFIER="002"><TI.ART>(Articles 2 to 9: free)</TI.ART></ARTICLE>'
    body = consolidation(article(1, alinea("Oil.")) + free + article(10, alinea("Gas.")))
    shown, _ = shown_by_the_reader(body)
    assert "(Articles 2 to 9: free)" in [unit.text for unit in shown]
    assert not reading(body).differs
    without = [unit for unit in shown if not unit.path.startswith("txt")]
    assert not reading(body, without).differs


def test_the_words_of_an_articles_title_that_are_not_its_number() -> None:
    new = '<ARTICLE IDENTIFIER="007A"><TI.ART>Article 7a (new)</TI.ART>{}</ARTICLE>'
    body = consolidation(new.format("<STI.ART>Fuels</STI.ART>" + alinea("Oil.")))
    ours = Shown("art_7A", "7A", "(new) Fuels", "Oil.")
    assert not reading(body, [ours]).differs
    assert not reading(body, [ours._replace(heading="Fuels")]).differs
    assert reading(body, [ours._replace(heading="(old) Fuels")]).differs


def test_a_label_that_is_a_sentence_stands_in_front_of_the_title() -> None:
    label = "<TI.ART>(Articles 2 and 3: new)</TI.ART><STI.ART>Fuels</STI.ART>"
    body = consolidation(f'<ARTICLE IDENTIFIER="002">{label}{alinea("Oil.")}</ARTICLE>')
    shown, _ = shown_by_the_reader(body)
    assert shown[0].heading == "(Articles 2 and 3: new) Fuels"
    assert not reading(body, shown).differs


def test_another_title_that_stands_deeper_in_an_annex_is_not_its_own() -> None:
    inside = "<GR.SEQ><TITLE><TI><P>Vessels</P></TI></TITLE><P>Oil.</P></GR.SEQ>"
    body = consolidation(article(1, alinea("Gas.")), annex("I", inside))
    shown, _ = shown_by_the_reader(body)
    assert not reading(body, shown).differs
    assert shown[-1].heading == "ANNEX I"
    found = reading(body, [shown[0], shown[-1]._replace(heading="Vessels", text="Vessels\nOil.")])
    assert {"missing", "extra"} & set(found.kinds)


@pytest.mark.parametrize("words", ["on re-use:", "of oil", "on"])
def test_a_title_that_goes_on_behind_its_number(words: str) -> None:
    """The "on" is no letter of the number, as in "Article 51 A"."""
    title = f'<TI.ART><HT TYPE="NORMAL">Article 51 {words}</HT></TI.ART>'
    body = consolidation(f'<ARTICLE IDENTIFIER="051">{title}{alinea("Oil.")}</ARTICLE>')
    shown, _ = shown_by_the_reader(body)
    assert shown[0].heading == words
    found = reading(body, shown)
    assert (found.kinds, found.contradicts) == ({}, 0)
    body = consolidation(
        f'<ARTICLE IDENTIFIER="051">{title}{alinea("Oil.")}</ARTICLE>'.replace(words, "AB")
    )
    assert reading(body, [shown[0]._replace(heading=None)]).contradicts == 1


def test_an_annex_that_has_its_title_deeper_inside() -> None:
    inside = "<GR.SEQ><TITLE><TI><P>Fuels of the port</P></TI></TITLE><P>Oil.</P></GR.SEQ>"
    body = consolidation(
        article(1, alinea("Gas.")), f"<CONS.ANNEX><P>First.</P>{inside}</CONS.ANNEX>"
    )
    shown, _ = shown_by_the_reader(body)
    assert shown[-1].heading == "Fuels of the port"
    assert not reading(body).differs


def test_a_deeper_title_is_no_heading_of_an_annex_that_has_its_own() -> None:
    title = "<TITLE><TI><P>ANNEX</P></TI></TITLE>"
    inside = "<P>Gas and oil.</P><P>Model ANNEX</P><P>Coal.</P>"
    body = consolidation(article(1, alinea("Gas.")), f"<CONS.ANNEX>{title}{inside}</CONS.ANNEX>")
    shown, _ = shown_by_the_reader(body)
    assert shown[-1].heading == "ANNEX"
    assert not reading(body, shown).differs
    wrong = shown[-1]._replace(heading="Model ANNEX", text=f"ANNEX\n{shown[-1].text}")
    assert reading(body, [*shown[:-1], wrong]).differs


def test_words_in_front_of_an_article_that_are_longer_than_its_title() -> None:
    body = consolidation(article(1, alinea("Oil is a fuel.")))
    [ours], _ = shown_by_the_reader(body)
    more = ours._replace(text=f"A sentence that is not in the file. {ours.text}")
    assert set(reading(body, [more]).kinds) == {"extra"}


def _in_folders(files: Mapping[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return buffer.getvalue()


def test_two_files_of_one_name_in_different_folders() -> None:
    """Some ZIPs have a folder for each file. An included file is the one in the same folder."""
    act = f"<ACT><ENACTING.TERMS>{article(1, alinea('Gas.'))}</ENACTING.TERMS></ACT>"
    title = "<TITLE><TI><P>ANNEX I</P></TI></TITLE>"
    include = '<INCL.ELEMENT FILEREF="b.xml"/>'
    annexed = f"<ANNEX>{title}<CONTENTS><P>Oil.</P>{include}</CONTENTS></ANNEX>"
    coal, wood = (
        f"<ANNEX><CONTENTS><P>{word}.</P></CONTENTS></ANNEX>" for word in ("Coal", "Wood")
    )
    first, second = Shown("art_1", "1", None, "Gas."), Shown("anx_I", "I", "ANNEX I", "Oil.\nCoal.")
    body = _in_folders({"x/a.xml": act, "y/a.xml": annexed, "y/b.xml": coal})
    assert not reading(body, [first, second]).differs
    body = _in_folders({"x/a.xml": act, "y/a.xml": annexed, "v/b.xml": coal})
    assert not reading(body, [first, second]).differs
    body = _in_folders({"x/a.xml": act, "y/a.xml": annexed, "y/b.xml": coal, "z/b.xml": wood})
    wooden = Shown("anx_2", "2", None, "Wood.")
    assert not reading(body, [first, second, wooden]).differs
    assert reading(body, [first, second]).kinds == {"missing": 4}
    body = _in_folders({"x/a.xml": act, "y/a.xml": annexed, "v/b.xml": coal, "z/b.xml": wood})
    assert reading(body, [first, second]).absent_file == 1  # nobody can say which it is


@pytest.mark.parametrize("given", ["v/b.xml", "b.xml", "../v/b.xml", "a/b.xml", "q/b.xml"])
def test_a_name_with_its_folder(given: str) -> None:
    """It says which of two files of one name it is, from the ZIP or from the file's folder."""
    include = f'<INCL.ELEMENT FILEREF="{given}"/>'
    act = f"<ACT>{article(1, alinea('Gas.') + include)}</ACT>"
    coal, wood = "<TBL><P>Coal.</P></TBL>", "<TBL><P>Wood.</P></TBL>"
    named = {
        "v/b.xml": "v/b.xml",
        "b.xml": "y/b.xml",
        "../v/b.xml": "v/b.xml",
        "a/b.xml": "y/a/b.xml",
        "q/b.xml": "y/b.xml",
    }
    files = {"y/a.xml": act, named[given]: coal, "z/b.xml": wood}
    included = second_reading._Names(
        {name: text.encode() for name, text in files.items()}, math.inf
    )
    assert included.included(given, "y/a.xml") == named[given]


def test_files_without_a_number_follow_their_names_and_not_their_folders() -> None:
    act = f"<ACT>{article(1, alinea('Gas.'))}</ACT>"
    coal = "<ANNEX><CONTENTS><P>Coal.</P></CONTENTS></ANNEX>"
    shown = [Shown("art_1", "1", None, "Gas."), Shown("anx_1", "1", None, "Coal.")]
    assert not reading(_in_folders({"z/a.xml": act, "b/b.xml": coal}), shown).differs


def test_a_table_that_sets_articles_side_by_side() -> None:
    def cell(n: int, text: str) -> str:
        return f'<CELL COL="{n}">{article(1, alinea(text))}</CELL>'

    row = f"<ROW>{cell(1, 'Oil is a fuel.')}{cell(2, 'Oil is no fuel.')}</ROW>"
    body = consolidation(f"<TBL><CORPUS>{row}</CORPUS></TBL>")
    shown = [
        Shown("art_1", "1", None, "Oil is a fuel."),
        Shown("art_1@2", "1", None, "Oil is no fuel."),
    ]
    assert not reading(body, shown).differs
    assert reading(body, shown[:1]).missing > 0


def test_a_paragraph_beside_its_amendment() -> None:
    """The titles of the articles stand in one row, their paragraphs in the rows below it."""
    title = '<ARTICLE IDENTIFIER="001"><TI.ART>Article 1</TI.ART></ARTICLE>'
    rows = "".join(
        f'<ROW><CELL COL="1">{left}</CELL><CELL COL="2">{right}</CELL></ROW>'
        for left, right in ((title, title), (alinea("Oil is a fuel."), alinea("Oil is no fuel.")))
    )
    body = consolidation(f"<TBL><CORPUS>{rows}</CORPUS></TBL>")
    text = "Article 1\nArticle 1\nOil is a fuel.\nOil is no fuel."
    assert not reading(body, [Shown("txt", None, None, text)]).differs
    without = text.replace("Oil is no fuel.", "")
    assert reading(body, [Shown("txt", None, None, without)]).rows > 0


def test_a_table_in_a_note() -> None:
    """It is no table of ours: the note is one line."""
    note = f'<NOTE NOTE.ID="E0001"><P>Of</P>{_table(["Gas", "", "5"])}</NOTE>'
    for place in (_table(["Oil", "", f"12{note}"]), alinea(f"Oil{note} is a fuel.")):
        body = consolidation(article(1, place))
        shown, _ = shown_by_the_reader(body)
        assert not reading(body, shown).differs


def test_the_notes_of_the_text_around_the_articles() -> None:
    note = '<NOTE NOTE.ID="E0001"><P>Of the port of 1994.</P></NOTE>'
    body = consolidation(f"<P>Having regard to oil{note}</P>" + article(1, alinea("Gas.")))
    shown, _ = shown_by_the_reader(body)
    assert shown[0].path == "txt"
    assert not reading(body, shown).differs
    assert reading(body, changed(shown, "1994", "1995")).sample["extra"].startswith("a note of txt")
    assert reading(body, changed(shown, "note 1: Of the port of 1994.", "")).differs


def test_one_article_too_few_does_not_move_the_others() -> None:
    same = "shall be sold in the port on the first day of each month."
    names = [f"{name} {same}" for name in ("Oil", "Gas", "Coal", "Peat")]
    body = consolidation("".join(article(n, alinea(t)) for n, t in enumerate(names, start=1)))
    shown, _ = shown_by_the_reader(body)
    ours = [shown[0], shown[2]._replace(text=f"{names[2]} Not."), shown[3]]
    found = reading(body, ours)
    assert "order" not in found.kinds, "Article 3 stands beside Article 3"
    assert found.extra == 1  # "N": the other letters are among those that are missing
    assert "[Gas shall" in found.sample["missing"]


def test_what_the_file_says_about_other_acts_is_no_text() -> None:
    about = "<BIB.DOC><P>Published in 1994.</P></BIB.DOC>"
    body = consolidation(about + article(1, alinea("Oil.")))
    shown, _ = shown_by_the_reader(body)
    assert not reading(body, shown).differs


def test_a_table_inside_a_cell() -> None:
    inner = "<TBL><CORPUS><ROW><CELL>5</CELL><CELL>tonnes</CELL></ROW></CORPUS></TBL>"
    outer = f"<TBL><CORPUS><ROW><CELL>Oil</CELL><CELL>{inner}</CELL></ROW></CORPUS></TBL>"
    body = consolidation(article(1, outer))
    assert not reading(body).differs
    shown, _ = shown_by_the_reader(body)
    assert reading(body, changed(shown, "tonnes", "")).rows > 0


def test_a_quotation_mark_whose_code_is_a_letter() -> None:
    _agrees(article(1, alinea('<QUOT.START CODE="0219"/>i oil is a fuel.')), "și oil")


# --- more files in one ZIP ------------------------------------------------------------- #


def _act(files: Mapping[str, str | bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return buffer.getvalue()


def _numbered(tag: str, number: str, contents: str) -> str:
    bib = f"<BIB.INSTANCE><NO.SEQ>{number}</NO.SEQ></BIB.INSTANCE>"
    return f"<{tag}>{bib}{contents}</{tag}>"


ACT = _numbered("ACT", "0004", f"<ENACTING.TERMS>{article(1, alinea('Oil.'))}</ENACTING.TERMS>")
FIRST = _numbered("ANNEX", "0004.0001", "<TITLE><TI><P>ANNEX I</P></TI></TITLE><P>Gas.</P>")
SECOND = _numbered("ANNEX", "0004.0002", "<TITLE><TI><P>ANNEX II</P></TI></TITLE><P>Coal.</P>")
OURS = [
    Shown("art_1", "1", None, "Oil."),
    Shown("anx_I", "I", "ANNEX I", "Gas."),
    Shown("anx_II", "II", "ANNEX II", "Coal."),
]


def test_the_annexes_stand_in_the_order_of_their_own_numbers() -> None:
    body = _act({"a.xml": SECOND, "b.xml": FIRST, "c.xml": ACT})
    assert not reading(body, OURS).differs
    assert reading(body, [OURS[0], OURS[2], OURS[1]]).order > 0


def test_another_act_of_the_same_issue_is_not_ours() -> None:
    other = _numbered("ACT", "0005", "<P>Peat.</P>")
    assert not reading(_act({"a.xml": ACT, "b.xml": FIRST, "c.xml": other}), OURS[:2]).differs


def _moved(names: Mapping[str, str], *more: str) -> bytes:
    """An annex with two files in it. `names` says in which file of the ZIP each one is."""
    include = "".join(f'<INCL.ELEMENT FILEREF="{name}.xml"/>' for name in ("c", "d", *more))
    title = "<TITLE><TI><P>ANNEX I</P></TI></TITLE>"
    files = {
        "a": ACT,
        "b": _numbered("ANNEX", "0004.0001", f"{title}<CONTENTS>{include}</CONTENTS>"),
        "c": _numbered("ANNEX", "0004.0001.0001", "<CONTENTS><P>Coal.</P></CONTENTS>"),
        "d": _numbered("ANNEX", "0004.0001.0002", "<CONTENTS><P>Wood.</P></CONTENTS>"),
    }
    return _act({f"{names[name]}.xml": text for name, text in files.items()})


IN_AN_ANNEX = [OURS[0], Shown("anx_I", "I", "ANNEX I", "Coal.\nWood.")]


@pytest.mark.parametrize("places", ["abcd", "bcda", "cabd", "dcba", "acbd"])
def test_names_that_are_on_the_wrong_files(places: str) -> None:
    """Regulation (EU) 2015/864: the files' own numbers say which ones an annex includes."""
    body = _moved(dict(zip("abcd", places, strict=True)))
    assert not reading(body, IN_AN_ANNEX).differs
    other = IN_AN_ANNEX[1]._replace(text="Wood.\nCoal.")
    assert reading(body, [IN_AN_ANNEX[0], other]).order == 1


def test_an_annex_that_includes_its_files_in_another_order_than_their_numbers() -> None:
    """The names count, as they are all on files of this annex. But somebody has to look: one of
    the annexes of some 12,000 is so, and two names can have changed places."""
    body = _moved({"a": "a", "b": "b", "c": "d", "d": "c"})
    other = IN_AN_ANNEX[1]._replace(text="Wood.\nCoal.")
    found = reading(body, [IN_AN_ANNEX[0], other])
    assert found.kinds == {"order": 1}
    assert found.sample["order"].startswith("b.xml includes its parts in another order")


def test_an_annex_of_another_act_with_its_parts_in_another_order() -> None:
    names = "".join(f'<INCL.ELEMENT FILEREF="{name}.xml"/>' for name in "de")
    files = {"a.xml": ACT, "b.xml": FIRST, "c.xml": _numbered("ANNEX", "0005.0001", names)}
    files |= {"d.xml": _numbered("ANNEX", "0005.0001.0002", "<P>Peat.</P>")}
    files |= {"e.xml": _numbered("ANNEX", "0005.0001.0001", "<P>Wood.</P>")}
    assert not reading(_act(files), OURS[:2]).differs


@pytest.mark.parametrize("names", ["abc", "cab"])
def test_an_included_file_that_is_not_there_beside_one_that_is_listed(names: str) -> None:
    """The listed one has the next number, and is another text: also when names are wrong."""
    include = '<INCL.ELEMENT FILEREF="p.xml"/>'
    title = "<TITLE><TI><P>ANNEX I</P></TI></TITLE><P>Gas.</P>"
    listed = _numbered("ANNEX", "0004.0001.0001", "<P>Listed.</P>")
    texts = (ACT, _numbered("ANNEX", "0004.0001", f"{title}{include}"), listed)
    body = _act({f"{name}.xml": text for name, text in zip(names, texts, strict=True)})
    shown = [*OURS[:2], Shown("anx_2", "2", None, "Listed.")]
    found = reading(body, shown)
    assert found.kinds == {"absent_file": 1}
    assert found.sample["absent_file"] == "the ZIP names p.xml and does not hold it"


def test_wrong_names_and_an_included_file_that_is_not_there() -> None:
    """`x` is on the act and `p` on nothing. Two other files have the next numbers."""
    include = "".join(f'<INCL.ELEMENT FILEREF="{name}.xml"/>' for name in "px")
    files = {"x.xml": ACT, "a.xml": _numbered("ANNEX", "0004.0001", include)}
    for n, name in enumerate("qr", start=1):
        files[f"{name}.xml"] = _numbered("ANNEX", f"0004.0001.000{n}", "<P>Wood.</P>")
    names = second_reading._Names({name: text.encode() for name, text in files.items()}, math.inf)
    assert names.included("p.xml", "a.xml") is None
    assert names.included("x.xml", "a.xml") == "x.xml"


def _sheet(*listed: tuple[str, str]) -> str:
    parts = "".join(
        f'<DOC.SUB.PUB NO.SEQ="{number}"><REF.PHYS FILE="{name}" TYPE="DOC.XML"/></DOC.SUB.PUB>'
        for number, name in listed
    )
    return f"<DOC><FMX>{parts}</FMX></DOC>"


PARTS = ("0004", "0004.0001", "0004.0001.0001")
PICTURE = "II*\x00" + "x" * 300


@pytest.mark.parametrize(
    ("listed", "names"),
    [
        ("abz", "bap"),  # its name is on the appendix, and the act and the annex have changed names
        ("abz", "abp"),  # only its name, and that of the appendix is on nothing
        ("abz", "baz"),  # its name is on a picture
    ],
)
def test_a_listed_appendix_never_stands_in_for_an_included_file(listed: str, names: str) -> None:
    """The annex includes `p.xml`, whose text is not in the ZIP."""
    title = "<TITLE><TI><P>ANNEX I</P></TI></TITLE><P>Gas.</P>"
    annex_i = _numbered("ANNEX", PARTS[1], f'{title}<INCL.ELEMENT FILEREF="p.xml"/>')
    texts = (ACT, annex_i, _numbered("ANNEX", PARTS[2], "<P>Listed.</P>"))
    files = {f"{name}.xml": text for name, text in zip(names, texts, strict=True)}
    files["s.doc.xml"] = _sheet(*zip(PARTS, (f"{name}.xml" for name in listed), strict=True))
    shown = [OURS[0], OURS[1]._replace(text="Gas.\nListed.")]
    found = reading(_act({"p.xml": PICTURE, **files}), shown)
    assert found.absent_file
    assert found.sample["absent_file"] == "the ZIP names p.xml and does not hold it"


@pytest.mark.parametrize(
    ("name", "listed"),
    [
        ("q.tif", [(PARTS[2], "q.tif")]),  # the sheet itself gives the appendix a picture's name
        ("q.doc.xml", [(PARTS[2], "q.doc.xml")]),  # or that of a sheet
        ("q.xml", [(PARTS[2], "q.xml"), ("0004.0002", "p.xml")]),  # a text that is on a picture
    ],
)
def test_one_odd_name_in_a_sheet_is_enough(name: str, listed: list[tuple[str, str]]) -> None:
    """The act and the annex have their own names, and the annex includes `p.xml`, a picture."""
    title = "<TITLE><TI><P>ANNEX I</P></TI></TITLE><P>Gas.</P>"
    files = {
        "a.xml": ACT,
        "b.xml": _numbered("ANNEX", PARTS[1], f'{title}<INCL.ELEMENT FILEREF="p.xml"/>'),
        name: _numbered("ANNEX", PARTS[2], "<P>Listed.</P>"),
        "p.xml": PICTURE,
        "s.doc.xml": _sheet((PARTS[0], "a.xml"), (PARTS[1], "b.xml"), *listed),
    }
    shown = [OURS[0], OURS[1]._replace(text="Gas.\nListed.")]
    assert reading(_act(files), shown).absent_file


def test_two_sheets_say_nothing_of_the_names() -> None:
    """7 real ZIPs have more sheets than one. With wrong names the reader refuses such a ZIP."""
    title = "<TITLE><TI><P>ANNEX I</P></TI></TITLE>"
    files = {
        "a.xml": ACT,
        "b.xml": _numbered("ANNEX", PARTS[1], f'{title}<INCL.ELEMENT FILEREF="c.xml"/>'),
        "c.xml": _numbered("ANNEX", PARTS[2], "<P>Gas.</P>"),
        "s.doc.xml": _sheet((PARTS[0], "b.xml"), (PARTS[2], "c.xml")),
    }
    other = {"t.doc.xml": _sheet((PARTS[0], "a.xml"))}
    assert reading(_act(files), OURS[:2]).absent_file
    assert not reading(_act({**files, **other}), OURS[:2]).differs
    with pytest.raises(ParseError, match="2 description sheets"):
        shown_by_the_reader(_act({"x.xml": ACT, "y.xml": FIRST, **other, "s.doc.xml": _sheet()}))


def test_with_right_names_two_files_can_have_one_number() -> None:
    """24 real annexes include a file with the number of another one that the sheet lists."""
    include = '<INCL.ELEMENT FILEREF="c.xml"/>'
    title = "<TITLE><TI><P>ANNEX I</P></TI></TITLE>"
    files = {
        "a.xml": ACT,
        "b.xml": _numbered("ANNEX", PARTS[1], f"{title}{include}"),
        "c.xml": _numbered("ANNEX", PARTS[2], "<P>Coal.</P>"),
        "d.xml": _numbered("ANNEX", PARTS[2], "<P>Wood.</P>"),
        "s.doc.xml": _sheet((PARTS[0], "a.xml"), (PARTS[1], "b.xml"), (PARTS[2], "d.xml")),
    }
    shown = [OURS[0], OURS[1]._replace(text="Coal."), Shown("anx_2", "2", None, "Wood.")]
    assert not reading(_act(files), shown).differs


@pytest.mark.parametrize("last", ["0004.0001.0003", "0004.0003", "0005.0001.0003", ""])
def test_parts_that_fall_beside_one_with_an_odd_number(last: str) -> None:
    include = "".join(f'<INCL.ELEMENT FILEREF="{name}.xml"/>' for name in "cde")
    title = "<TITLE><TI><P>ANNEX I</P></TI></TITLE>"
    files = {"a.xml": ACT, "b.xml": _numbered("ANNEX", PARTS[1], f"{title}{include}")}
    numbers = ("0004.0001.0002", "0004.0001.0001", last)
    for name, number, word in zip("cde", numbers, ("Coal.", "Wood.", "Peat."), strict=True):
        text = _numbered("ANNEX", number, f"<P>{word}</P>")
        files[f"{name}.xml"] = text if number else f"<ANNEX><P>{word}</P></ANNEX>"
    found = reading(_act(files), [OURS[0], OURS[1]._replace(text="Coal.\nWood.\nPeat.")])
    assert found.kinds == {"order": 1}


@pytest.mark.parametrize("numbers", ["12", "21"])
def test_the_files_that_an_act_includes(numbers: str) -> None:
    """They have numbers of one place more as well. In all real acts those rise."""
    include = "".join(f'<INCL.ELEMENT FILEREF="{name}.xml"/>' for name in "cd")
    terms = f"<ENACTING.TERMS>{article(1, alinea('Gas.') + include)}</ENACTING.TERMS>"
    files = {"a.xml": _numbered("ACT", "0004", terms)}
    for name, number, word in zip("cd", numbers, ("Coal.", "Wood."), strict=True):
        files[f"{name}.xml"] = _numbered("ANNEX", f"0004.000{number}", f"<P>{word}</P>")
    found = reading(_act(files), [Shown("art_1", "1", None, "Gas.\nCoal.\nWood.")])
    assert found.kinds == ({} if numbers == "12" else {"order": 1})


def test_the_name_of_an_included_file_is_on_a_picture() -> None:
    """The file is there, under another name: its number says which one it is."""
    body = io.BytesIO(_moved({"a": "a", "b": "b", "c": "c", "d": "e"}))
    with zipfile.ZipFile(body, "a") as archive:
        archive.writestr("d.xml", b"II*\x00" + bytes(range(256)))
    assert not reading(body.getvalue(), IN_AN_ANNEX).differs


def test_the_search_for_one_name_looks_at_the_clock() -> None:
    names = second_reading._Names({"a.xml": ACT.encode()}, math.inf)
    names._until = 0.0
    with pytest.raises(second_reading.SecondReadingError, match="30 seconds"):
        names.included("b.xml", "a.xml")


def test_an_annex_that_names_thousands_of_files_takes_no_time() -> None:
    """Names that are on no file of the annex, in a thousand annexes."""
    include = "".join(f'<INCL.ELEMENT FILEREF="{n}.xml"/>' for n in range(1_000))
    files = {f"a{n}.xml": _numbered("ANNEX", f"4.{n}", include).encode() for n in range(1, 1_200)}
    took = processor_time(lambda: second_reading._Names(files, math.inf))
    assert took < 5  # 0.5, and 20 when every number was sought again for each annex
    with pytest.raises(second_reading.SecondReadingError, match="30 seconds"):
        second_reading._Names(files, 0.0)


def _name_in(number: str, *others: str) -> str | None:
    """The file that `a`, with this number, calls `b`. The others are `b`, `c` and on."""
    include = '<INCL.ELEMENT FILEREF="b.xml"/><INCL.ELEMENT FILEREF="c.xml"/>'
    files = {"a.xml": _numbered("ANNEX", number, include)}
    files |= {
        f"{name}.xml": _numbered("ANNEX", n, "") for name, n in zip("bcdef", others, strict=False)
    }
    names = second_reading._Names({name: text.encode() for name, text in files.items()}, math.inf)
    return names.included("b.xml", "a.xml")


def test_only_a_number_for_each_file_says_more_than_the_names() -> None:
    assert _name_in("4.1", "5.1", "5.2", "4.1.1", "4.1.2") == "d.xml"
    assert _name_in("4.1", "5.1", "5.2", "4.1.1", "4.1.2", "4.1.1") == "b.xml", "two of one number"
    assert _name_in("4.1", "5.1", "5.2", "4.1.1", "4.1.3") == "b.xml", "none for the second"
    assert _name_in("4", "5.1", "5.2", "4.1", "4.2") == "b.xml", "those are the act's annexes"


def test_names_on_the_wrong_files_and_not_a_number_for_each() -> None:
    """Nothing says which file the third one is, so the names stay and the text differs."""
    names = {"a": "b", "b": "c", "c": "d", "d": "a"}
    with pytest.raises(second_reading.SecondReadingError, match="include each other"):
        read_again(_moved(names, "e"), IN_AN_ANNEX, [])


def test_a_file_that_another_one_includes_has_its_place_there() -> None:
    text = f'<P>Gas.</P><INCL.ELEMENT FILEREF="b.xml" TYPE="FORMEX.DOC"/>{alinea("Wood.")}'
    act = f"<ACT><ENACTING.TERMS>{article(1, text)}</ENACTING.TERMS></ACT>"
    body = _act({"a.xml": act, "b.xml": "<TBL><TITLE><TI><P>Coal.</P></TI></TITLE></TBL>"})
    assert not reading(body, [Shown("art_1", "1", None, "Gas.\nCoal.\nWood.")]).differs
    assert reading(body, [Shown("art_1", "1", None, "Gas.\nWood.\nCoal.")]).order == 1


def test_files_that_include_each_other() -> None:
    one, two = (f'<ACT><P>Oil.</P><INCL.ELEMENT FILEREF="{n}.xml"/></ACT>' for n in "bc")
    body = _act({"a.xml": one, "b.xml": two, "c.xml": one})
    with pytest.raises(second_reading.SecondReadingError, match="include each other"):
        read_again(body, [], [])


def test_a_file_that_is_included_too_often(monkeypatch: pytest.MonkeyPatch) -> None:
    often = '<INCL.ELEMENT FILEREF="b.xml"/>' * 50
    body = _act({"a.xml": f"<ACT><P>Oil.</P>{often}</ACT>", "b.xml": f"<TBL>{'x' * 1_000}</TBL>"})
    assert read_again(body, [], []) is not None
    monkeypatch.setattr(second_reading, "MAX_BYTES", 20_000)
    with pytest.raises(second_reading.SecondReadingError, match="with the files in it"):
        read_again(body, [], [])


def test_thousands_of_articles_that_are_the_same_take_no_time() -> None:
    texts = ("Deleted." if n % 2 else f"Oil {n}." for n in range(1_600))
    body = consolidation("".join(article(n, alinea(text)) for n, text in enumerate(texts, 1)))
    shown, _ = shown_by_the_reader(body)
    ours = changed(shown, "Oil", "Gas")  # so no two that are the same stand beside each other
    assert reading(body, ours).differs
    assert processor_time(lambda: reading(body, ours)) < 3  # 0.2; 15 when each was sought


def test_a_text_that_the_file_names_and_does_not_hold() -> None:
    text = f'{alinea("Gas.")}<INCL.ELEMENT FILEREF="b.xml" TYPE="FORMEX.DOC"/>'
    body = _act({"a.xml": f"<ACT>{article(1, text)}</ACT>"})
    found = reading(body, [Shown("art_1", "1", None, "Gas.")])
    assert (found.kinds, found.unknown) == ({"absent_file": 1}, {})
    assert found.sample["absent_file"] == "the ZIP names b.xml and does not hold it"
    picture = f"<ACT>{article(1, alinea('Gas.') + '<INCL.ELEMENT FILEREF="b.tif"/>')}</ACT>"
    found = reading(_act({"a.xml": picture}), [Shown("art_1", "1", None, "Gas.")])
    assert (found.kinds, found.unknown) == ({}, {})


@pytest.mark.parametrize("encoding", ["klingon", "utf-7", "shift_jis", "idna"])
def test_a_file_in_an_alphabet_that_nobody_knows(encoding: str) -> None:
    text = f"<?xml version='1.0' encoding='{encoding}'?><ACT><P>Oil.</P></ACT>"
    with pytest.raises(second_reading.SecondReadingError, match="cannot be read"):
        read_again(_act({"a.xml": text}), [], [])


def test_a_text_with_the_name_of_a_picture_that_it_names_itself() -> None:
    act = f"<ACT>{article(1, alinea('Oil.') + "<INCL.ELEMENT FILEREF='a.tif'/>")}</ACT>"
    assert not reading(_act({"a.tif": act}), OURS[:1]).differs


# --- what it does not know ----------------------------------------------------------- #


def test_an_element_that_no_stored_file_has() -> None:
    body = consolidation(article(1, alinea("Oil <SHINY>is</SHINY> a fuel.")))
    found = reading(body, [Shown("art_1", "1", None, "Oil is a fuel.")])
    assert found.unknown == {"element SHINY": 1}
    assert not found.differs


def test_a_kind_of_change_that_we_do_not_know() -> None:
    body = consolidation(article(1, marked(alinea("Oil is a fuel."), "SUSPENDED")))
    found = reading(body, [Shown("art_1", "1", None, "Oil is a fuel.")])
    assert found.unknown == {"change SUSPENDED": 1}


@pytest.mark.parametrize(
    ("name", "known"),
    [
        ("element TBL", True),
        ("element SHINY", False),
        ("change DELETED", True),
        ("change SUSPENDED", False),
        ("change ", False),
        ("change TBL", False),
    ],
)
def test_a_name_that_was_learned_since(name: str, known: bool) -> None:
    assert second_reading.is_known(name) is known


def test_the_names_of_a_file_that_the_reader_refused() -> None:
    body = consolidation(article(1, marked(alinea("Oil."), "SUSPENDED") + "<SHINY/>"))
    assert second_reading.unknown_names(body) == {"change SUSPENDED": 1, "element SHINY": 1}


def test_a_long_or_strange_name_is_cut() -> None:
    body = consolidation(article(1, f"<A{'b' * 500}/>"))
    (name,) = second_reading.unknown_names(body)
    assert len(name) <= 80


# --- what it cannot read -------------------------------------------------------------- #


def test_a_text_that_is_no_formex(eu_cellar: RegisteredSource) -> None:
    files = {f.name: f.raw_path.read_bytes() for f in fixtures_of(eu_cellar)}
    xhtml = files["xhtml_zip_decision_with_agreement_nl"]
    assert read_again(xhtml, [], []) is None
    assert read_again(b"<html><body>Oil</body></html>", [], []) is None
    assert second_reading.unknown_names(xhtml) == {}


def test_an_empty_sign_of_a_function_is_shown_as_f() -> None:
    formula = (
        "<P><FORMULA><EXPR>y</EXPR><OP.CMP TYPE='EQ'/><FUNCTION/> <EXPR>x</EXPR></FORMULA></P>"
    )
    body = consolidation(article(1, formula))
    texts = read_formex(body).units.provisions()
    assert "f" in texts[0].text and "f(" not in texts[0].text
    assert not reading(body).differs
    more = [Shown(u.path, u.number, u.heading, f"{u.text} f(x)") for u in texts]
    assert reading(body, more).extra == 2


# --- the real files ------------------------------------------------------------------- #


def test_todays_reader_agrees_on_every_real_file(eu_cellar: RegisteredSource) -> None:
    compared = 0
    for fixture in fixtures_of(eu_cellar):
        body = fixture.raw_path.read_bytes()
        if "xhtml" in fixture.name or read_again(body, [], []) is None:
            continue
        found = reading(body)
        assert not found.differs, (fixture.name, found)
        assert found.unknown == {}, fixture.name
        compared += 1
    assert compared >= 12


def test_a_run_can_call_it_with_what_the_collector_made(eu_cellar: RegisteredSource) -> None:
    reader = second_reader(eu_cellar)
    assert reader is not None
    body = consolidation(article(1, alinea("Oil is a fuel.") + marked(alinea("Gas is one too."))))
    read = read_formex(body)
    texts = read.units.provisions()
    found = reader.second_reading(body, texts, read.deleted, on=date(2026, 1, 1))
    assert found is not None and found.kinds == {}
    wrong = [text.model_copy(update={"text": f"{text.text} Gas is one too."}) for text in texts]
    found = reader.second_reading(body, wrong, read.deleted, on=date(2026, 1, 1))
    assert found is not None and set(found.kinds) == {"extra"}
    assert reader.unknown_names(consolidation("<OIL/>")) == {"element OIL": 1}


@pytest.mark.parametrize(
    ("name", "extra", "rows"),
    [
        ("deleted_annex_consolidation_en", 3270, 15),  # it knows no marks and drops empty cells
        ("formex03_regulation_en", 0, 60),  # an act: only the empty cells of its tables
    ],
)
def test_what_a_careless_reader_would_make_of_them(
    eu_cellar: RegisteredSource, name: str, extra: int, rows: int
) -> None:
    body = next(f.raw_path for f in fixtures_of(eu_cellar) if f.name == name).read_bytes()
    recorded = json.loads(RECORDED.read_text())[f"{name}.raw.zip"]
    found = reading(body, [Shown(*unit) for unit in recorded])
    assert (found.missing, found.extra, found.rows) == (0, extra, rows)
    assert found.differs


def test_it_shares_no_code_with_the_reader() -> None:
    tree = ast.parse(Path(second_reading.__file__).read_text())
    used = {
        (node.module or "") if isinstance(node, ast.ImportFrom) else alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import | ast.ImportFrom)
        for alias in node.names
    }
    assert used
    assert {name.partition(".")[0] for name in used} <= sys.stdlib_module_names


JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x02\x01\x02X\x02X\x00\x00\xff\xe1\t\xa4"
"""The first bytes of a picture in 22006A1229(04), French, version of 2012-06-18."""


@pytest.mark.parametrize("name", ["map.tif", "map.xml", "map"])
@pytest.mark.parametrize(
    "first", [JPEG, b"GIF89a", b"\x89PNG\r\n\x1a\n", b"II*\x00", b"MM\x00*", b"%PDF-1.4"]
)
@pytest.mark.parametrize("chance", [b"<Z", b"<ANNEX>", b"<DOC>", b"<a"])
def test_a_picture_with_a_tag_by_chance_is_no_text(first: bytes, name: str, chance: bytes) -> None:
    """Six pictures of that file have `<` and a capital in their first 4,096 bytes."""
    picture = first + bytes(2000) + chance + bytes(range(256)) * 20
    found = reading(_act({"a.xml": ACT, "b.xml": FIRST, name: picture}), OURS[:2])
    assert not found.differs


@pytest.mark.parametrize(
    "before", ["", "\n\n  ", "\ufeff", "\ufeff\r\n", '<?xml version="1.0"?>\n', "<!-- <Z -->"]
)
def test_what_can_stand_before_the_first_tag_of_a_text(before: str) -> None:
    """The reader takes such a file for a text, so the second reading has to see it too."""
    files = {"a.xml": ACT, "b.xml": before + FIRST}
    assert not reading(_act(files), OURS[:2]).differs
    changed = [OURS[0], OURS[1]._replace(text="Oil.")]
    assert reading(_act(files), changed).missing


def test_no_more_than_two_sheets_are_unpacked(monkeypatch: pytest.MonkeyPatch) -> None:
    """One is used, and a second one says that none is. A ZIP can hold thousands of them."""
    sheet = f"<DOC>{' ' * 20_000}</DOC>"
    files = {"a.xml": ACT, "b.xml": FIRST, **{f"s{n}": sheet for n in range(50)}}
    sheets: list[bytes] = []
    assert len(list(second_reading._formex_files(_act(files), sheets))) == 2
    assert [len(one) for one in sheets] == [len(sheet)] * 2
    monkeypatch.setattr(second_reading, "_MAX_SHEET", 1000)
    sheets.clear()
    assert len(list(second_reading._formex_files(_act(files), sheets))) == 2
    assert max(map(len, sheets)) == second_reading._HEAD + 1000

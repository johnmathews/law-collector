"""Formulas as one line of text (W60): signs, brackets, fractions, roots, sums and scripts.
Every shape here occurs in a stored EU file, but for the ones that say they do not."""

# ruff: noqa: RUF001 - the minus and multiplication signs are what is tested

import logging
import math
import random
import re
import time
import xml.etree.ElementTree as ET

import pytest

from lawc.collectors.eu_cellar import formulas
from lawc.collectors.eu_cellar.text import render, render_notes

EQ, LT, LE = ('<OP.CMP TYPE="EQ"/>', '<OP.CMP TYPE="LT"/>', '<OP.CMP TYPE="LE"/>')
PLUS, MINUS = '<OP.MATH TYPE="PLUS"/>', '<OP.MATH TYPE="MINUS"/>'
TIMES, DOT, DIV = (f'<OP.MATH TYPE="{t}"/>' for t in ("CARTPROD", "MULT", "DIV"))


def tree(xml: str) -> ET.Element:
    return ET.fromstring(xml)  # noqa: S314 - written here


def lines(xml: str) -> list[str]:
    return render(tree(xml))


def formula(content: str, kind: str = ' TYPE="OUTLINE"') -> str:
    rendered = lines(f"<P><FORMULA{kind}>{content}</FORMULA></P>")
    assert len(rendered) == 1
    return rendered[0]


def frac(over: str, under: str) -> str:
    return f"<FRACTION><DIVIDEND>{over}</DIVIDEND><DIVISOR>{under}</DIVISOR></FRACTION>"


def bracket(content: str, kind: str = "BRACKET") -> str:
    return f'<EXPR TYPE="{kind}">{content}</EXPR>'


EMPTY_LIMITS = "<FUNCTION><OVER><IE/></OVER><UNDER><IE/></UNDER></FUNCTION>"


@pytest.mark.parametrize(
    ("content", "text"),
    [
        (f"<EXPR>a</EXPR>{EQ}<EXPR>b{PLUS}c</EXPR>", "a = b + c"),
        (f"<EXPR>a{MINUS} b{TIMES}c{DOT}d{DIV}e</EXPR>", "a − b × c · d / e"),
        (f"<EXPR>a{LT}b{LE}c</EXPR>", "a < b ≤ c"),
        ('a<OP.CMP TYPE="GT"/>b<OP.CMP TYPE="GE"/>c<OP.CMP TYPE="NE"/>d', "a > b ≥ c ≠ d"),
        ('a<OP.CMP TYPE="AP"/>b<OP.MATH TYPE="PLUSMINUS"/>c', "a ≈ b ± c"),
        # A sign in front of a term, not between two.
        (f"<EXPR>{MINUS}a</EXPR>{EQ}<EXPR>{MINUS}b</EXPR>", "−a = −b"),
        (f"a{TIMES}{bracket(f'{MINUS}b')}", "a × (−b)"),
        # Signs that are characters stay as they are.
        ("c = a + b", "c = a + b"),
        ("a-10", "a-10"),
        ("[a]", "[a]"),
    ],
)
def test_signs(content: str, text: str) -> None:
    assert formula(content) == text


@pytest.mark.parametrize(
    ("content", "text"),
    [
        (f"<EXPR>RVC{bracket('%')}</EXPR>", "RVC(%)"),
        (f"a{TIMES}{bracket(f'b{PLUS}c')}", "a × (b + c)"),
        (bracket("a", "SQBRACKET") + bracket("b", "BRACE") + bracket("c", "BAR"), "[a]{b}|c|"),
        (bracket("a", "NONE"), "a"),
        (bracket(f"{bracket('a')}{MINUS}{bracket('b')}", "SQBRACKET"), "[(a) − (b)]"),
        (f"{bracket(' a ')}{EQ}b", "(a) = b"),
    ],
)
def test_brackets(content: str, text: str) -> None:
    assert formula(content) == text


@pytest.mark.parametrize(
    ("content", "text"),
    [
        (frac("a", "b"), "a / b"),
        (frac("1", "2"), "1/2"),
        (frac(f"FOB{MINUS}VNM", "FOB") + TIMES + "100", "(FOB − VNM) / FOB × 100"),
        (frac("a", f"b{TIMES}c"), "a / (b × c)"),
        (frac("a", "2 m"), "a / (2 m)"),
        (frac("<FMT.VALUE>0,566</FMT.VALUE>", "t"), "0,566 / t"),
        # A bracket that is there already does not get another.
        (frac(bracket(f"a{PLUS}b"), "c"), "(a + b) / c"),
        (frac(bracket("a") + bracket("b"), "c"), "((a)(b)) / c"),
        # A fraction in a fraction.
        (frac(frac("a", "b"), "c"), "(a / b) / c"),
        (frac("a", frac("b", "c")), "a / (b / c)"),
        (frac("1", f"{frac('1', 'a')}{PLUS}{frac('1', 'b')}"), "1 / (1 / a + 1 / b)"),
        # What stands beside a fraction does not become part of it.
        (frac("a", "b") + "x", "(a / b) x"),
        (frac("a", "b") + "<EXPONENT>2</EXPONENT>", "(a / b)^2"),
        (f"<EXPR>{frac('a', 'b')}</EXPR><EXPR>x</EXPR>", "(a / b) x"),
        (f"ln {frac('a', 'b')}", "ln (a / b)"),
        (f"T{frac('a', 'b')}", "T (a / b)"),
        (f"x{DIV}{frac('a', 'b')}", "x / (a / b)"),
        (f"x{MINUS}{frac('a', 'b')}{MINUS}y", "x − a / b − y"),
        (f"{frac('a', 'b')}{frac('c', 'd')}", "(a / b) (c / d)"),
        (frac(f"{MINUS}a", f"{MINUS}b"), "−a / (−b)"),
        # Bars as brackets are no sign between two terms.
        (bracket("c", "BAR") + frac(f"{MINUS}a", "b"), "|c| (−a / b)"),
        (frac("a", "b") + bracket("x", "BAR"), "(a / b)|x|"),
        (bracket(frac("a", "b"), "BAR"), "|a / b|"),
        # A number with a fraction of figures behind it is a mixed number (no such file).
        ("2" + frac("1", "2"), "2 1/2"),
        ("x = 2 " + frac("1", "2") + f"{MINUS}y", "x = 2 1/2 − y"),
        (f"a{MINUS}2{frac('1', '2')}x", "a − (2 1/2) x"),
        (frac(f"2{frac('1', '2')}", "3"), "(2 1/2) / 3"),
        ("x<IND>2</IND>" + frac("1", "2"), "x_2 (1 / 2)"),
        ("x<HT>2</HT>" + frac("1", "2"), "x2 (1 / 2)"),
        ("1,5" + frac("1", "2"), "1,5 (1 / 2)"),
        # A part that is missing leaves its place empty: nothing is made up (no such file).
        (frac("", "b"), "/ b"),
    ],
)
def test_fractions(content: str, text: str) -> None:
    assert formula(content) == text


@pytest.mark.parametrize(
    ("content", "text"),
    [
        ("3<OVER/>4", "3/4"),
        ("<EXPR>A x N x I<OVER/>360</EXPR>", "(A x N x I) / 360"),
        ("<EXPR>= 10<OVER/>a</EXPR>", "= 10 / a"),
        # It never takes a comparison along (no such file).
        ("<EXPR>R = a<OVER/>b</EXPR>", "R = a / b"),
        ("<EXPR>a + 1<OVER/>b = c</EXPR>", "(a + 1) / b = c"),
        (f"<EXPR>R{LE}a<OVER/>b{LT}c</EXPR>", "R ≤ a / b < c"),
        ("<EXPR>R≥a<OVER/>b ≈ c<OVER/>d</EXPR>", "R≥a / b ≈ c / d"),
        ("<EXPR>1<OVER/>1 + τ</EXPR>", "1 / (1 + τ)"),
        ("<EXPR><EXPR>M2 - M0</EXPR><OVER/><EXPR>S</EXPR></EXPR> × 100", "(M2 - M0) / S × 100"),
        # In an EXPR the bar is as wide as the EXPR.
        (
            f"<EXPR>own funds {bracket('unquoted')}<OVER/>own funds {bracket('quoted')}</EXPR>",
            "(own funds (unquoted)) / (own funds (quoted))",
        ),
        ("<EXPR>SD<OVER/><ROOT/>n</EXPR>", "SD / √n"),
        # Beside one, it is as wide as the two next to it.
        (
            "DM = <EXPR>NT — N</EXPR><OVER/><EXPR>f</EXPR> × 100",
            "DM = (NT — N) / f × 100",
        ),
        (
            "<EXPR>a</EXPR><OVER/><EXPR>b</EXPR> × <EXPR>c</EXPR><OVER/><EXPR>d</EXPR>",
            "a / b × c / d",
        ),
        (
            "AI = <EXPR>35 %</EXPR><OVER/><EXPR><EXPR><EXPR>1</EXPR><OVER/><EXPR>3</EXPR></EXPR>"
            " + <EXPR><EXPR>2</EXPR><OVER/><EXPR>3</EXPR></EXPR><EXPR TYPE='BRACKET'>1 + r</EXPR>"
            "<IND LOC='SUP'>– 2</IND></EXPR> = 37 %",
            "AI = (35 %) / (1 / 3 + (2 / 3)(1 + r)^(– 2)) = 37 %",
        ),
    ],
)
def test_the_older_fraction_bar(content: str, text: str) -> None:
    assert formula(content, "") == text


def test_a_fraction_bar_of_which_the_reach_is_not_known_gets_no_brackets(
    caplog: pytest.LogCaptureFixture,
) -> None:
    content = "R = <EXPR>158</EXPR> EUR<OVER/><EXPR>206</EXPR> EUR = 76 %"
    with caplog.at_level(logging.WARNING):
        assert formula(content, "") == "R = 158 EUR / 206 EUR = 76 %"
    assert "fraction bar" in caplog.text


@pytest.mark.parametrize(
    ("content", "text", "logged"),
    [
        ("<ROOT/>a + b", "√a + b", "root"),
        ("AB<IND LOC='OVER'>—</IND>", "AB^—", "bar"),
        ("<FRACTION><EXPR>a</EXPR><EXPR>b</EXPR></FRACTION>", "[FRACTION] ab", "FRACTION"),
        (
            "<FRACTION>x<DIVIDEND>a</DIVIDEND><DIVISOR>b</DIVISOR></FRACTION>",
            "[FRACTION] x [DIVIDEND] a [DIVISOR] b",
            "FRACTION",
        ),
        ("<FRACTION><DIVIDEND>a</DIVIDEND></FRACTION>", "[FRACTION] [DIVIDEND] a", "FRACTION"),
        (
            "<SUM><UNDER>i</UNDER>x<UNDER>j</UNDER></SUM>y",
            "∑_i x [UNDER] j y",
            "UNDER",
        ),
    ],
)
def test_what_is_not_clear_keeps_its_characters_and_is_logged(
    content: str, text: str, logged: str, caplog: pytest.LogCaptureFixture
) -> None:
    # No stored file has one of these.
    with caplog.at_level(logging.WARNING):
        assert formula(content) == text
    assert logged in caplog.text


@pytest.mark.parametrize(
    ("content", "text"),
    [
        ("CDV<IND>chronic</IND>", "CDV_chronic"),
        ("10<EXPONENT>3</EXPONENT>", "10^3"),
        (f"10<EXPONENT>n{PLUS}1</EXPONENT>", "10^(n + 1)"),
        (f"10<EXPONENT>{MINUS}3</EXPONENT>", "10^−3"),
        (f"UPR<EXPONENT>{MINUS}</EXPONENT>{MINUS}a", "UPR^− − a"),
        ("x<EXPONENT>2i</EXPONENT>", "x^(2i)"),
        ("E<IND>1cm</IND><EXPONENT>1%</EXPONENT>", "E_1cm^1%"),
        ("m<IND>i,j</IND>", "m_(i,j)"),
        # A decimal gets brackets, so `x_1,2` is an index 1 with `,2` behind it.
        ("d<IND>PM<FMT.VALUE>2,5</FMT.VALUE></IND>", "d_(PM2,5)"),
        ("x<EXPONENT>0,5</EXPONENT>", "x^(0,5)"),
        ("x<IND>1</IND>,2", "x_1,2"),
        # An index of an index; two indexes beside each other.
        ("n<IND>P<IND>max</IND></IND>", "n_(P_max)"),
        ("σ<IND>R</IND><IND>o</IND>", "σ_R_o"),
        ("D<IND>t<EXPONENT>i</EXPONENT></IND>", "D_(t^i)"),
        # The space before an index goes; the next letter does not become part of it.
        ("m <IND>b</IND>", "m_b"),
        ("LCV<IND>i</IND>M<IND>i</IND>", "LCV_i M_i"),
        ("x<IND>i</IND>, y", "x_i, y"),
        ("x<IND>i</IND>(t)", "x_i(t)"),
        # The older forms, and emphasis inside one.
        ("x<IND LOC='SUB'>i</IND><IND LOC='SUP'>2</IND>", "x_i^2"),
        ("k<HT TYPE='SUB'>t</HT><HT TYPE='SUP'>2</HT>", "k_t^2"),
        ("<HT TYPE='ITALIC'>K</HT><IND><HT TYPE='ITALIC'>e</HT></IND>", "K_e"),
        ("a<IND/>b", "ab"),
        ("p <EXPR>= <IND LOC='SUB'>k</IND>q</EXPR>", "p = _k q"),
        (f"{frac('σ', f'x<EXPONENT>{MINUS}</EXPONENT>')}", "σ / x^−"),
    ],
)
def test_indexes_and_exponents(content: str, text: str) -> None:
    assert formula(content) == text


@pytest.mark.parametrize(
    ("content", "text"),
    [
        ("<SUM/>lnD", "∑ lnD"),
        (f"<SUM><OVER>n</OVER><UNDER>i{EQ}1</UNDER></SUM>x<IND>i</IND>", "∑_(i = 1)^n x_i"),
        ("<SUM><UNDER>i</UNDER></SUM> LGD<IND>i</IND>", "∑_i LGD_i"),
        ("<PRODUCT><OVER>7</OVER><UNDER>i</UNDER></PRODUCT>E", "∏_i^7 E"),
        ("<INTEGRAL><OVER>t</OVER><UNDER>0</UNDER></INTEGRAL>Q dt", "∫_0^t Q dt"),
        ("const <OP.MATH TYPE='MULT'/><INTEGRAL/>p", "const · ∫ p"),
        ("<SUM/><IND>all Ex</IND>CAP", "∑_(all Ex) CAP"),
        ("Σ<IND LOC='UNDER'>i=x</IND><IND LOC='OVER'>N</IND>W", "Σ_(i=x)^N W"),
        (f"<SUM/>{frac('a', 'b')}", "∑ (a / b)"),
        ("<SUM/><FUNCTION/><IND>i</IND>x<IND>i</IND>", "∑ f_i x_i"),
        (f"<FUNCTION/>{bracket('t')}", "f(t)"),
        # 32017R0654, annex VII: a function sign whose limits are empty.
        (f"<OVERLINE>{EMPTY_LIMITS}</OVERLINE><IND>nPDP</IND>", "overline(f)_nPDP"),
        ("<FUNCTION><OVER/><UNDER> </UNDER></FUNCTION><IND>i</IND>", "f_i"),
        # Anything else in it is shown by its name, so that somebody sees it.
        ("<FUNCTION><IND/></FUNCTION>", "[FUNCTION]"),
        ("<FUNCTION><OVER><SUM/></OVER></FUNCTION>", "[FUNCTION] [OVER] ∑"),
        ("<ROOT><EXPR>n</EXPR></ROOT>", "√(n)"),
        (f"<ROOT><EXPR>a{PLUS}b</EXPR></ROOT>c", "√(a + b) c"),
        ("<ROOT><DEGREE>3</DEGREE><EXPR>x</EXPR></ROOT>", "√[3](x)"),
        (frac("a", "<ROOT><EXPR>n</EXPR></ROOT>"), "a / √(n)"),
        (f"<ROOT><EXPR>{frac('m', '8')}</EXPR></ROOT>", "√(m / 8)"),
        ("s = <ROOT/>v", "s = √v"),
        ("U = <ROOT/><EXPR>a + b</EXPR>", "U = √(a + b)"),
        ("U = <ROOT/> <EXPR>a + b</EXPR>c", "U = √(a + b) c"),
        (f"<ROOT/>{frac('a', 'b')}", "√(a / b)"),
        (f"<ROOT/>{bracket('a')}", "√(a)"),
        # Words that are no degree are what the root covers.
        ("<ROOT>a+b</ROOT><EXPR>c</EXPR>", "√(a+b) c"),
        ("<ROOT>2</ROOT> = 1", "√(2) = 1"),
        # A ROOT with words only holds the degree: M = 2E / V², so V = √(1170 / M).
        ("V = <ROOT>2</ROOT><EXPR>1170<OVER/>M</EXPR>", "V = √[2](1170 / M)"),
        ("<OVERLINE>x</OVERLINE>", "overline(x)"),
        ("n<OVERLINE>x</OVERLINE>", "n overline(x)"),
        (f"<OVERLINE>e</OVERLINE><IND>r</IND>{EQ}1", "overline(e)_r = 1"),
        ("x<IND LOC='OVER'>—</IND> = 1", "overline(x) = 1"),
        ("Σ <HT TYPE='ITALIC'>x</HT><IND LOC='OVER'>–</IND>", "Σ overline(x)"),
        (frac("<OVERLINE>e</OVERLINE>", "<OVERLINE>d</OVERLINE>"), "overline(e) / overline(d)"),
    ],
)
def test_sums_roots_and_bars(content: str, text: str) -> None:
    assert formula(content) == text


def test_what_is_not_known_is_shown_by_its_name_and_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # None of these is in a stored file but IE, a character the source could not show.
    with caplog.at_level(logging.WARNING):
        assert formula('a<OP.MATH TYPE="TENSOR"/>b') == "a [OP.MATH TENSOR] b"
        assert formula("<IE/> = b") == "[IE] = b"
        assert formula("<ARROW/>x") == "[ARROW] x"
        assert formula(bracket("a", "ANGLE")) == "[ANGLE](a)"
        matrix = "<MATRIX><MROW><MCELL>a</MCELL><MCELL>b</MCELL></MROW></MATRIX>"
        assert formula(matrix) == "[MATRIX] [MROW] [MCELL] a [MCELL] b"
    for name in ("OP.MATH TENSOR", "IE", "ARROW", "ANGLE", "MATRIX"):
        assert name in caplog.text


def test_a_formula_in_a_sentence_stays_in_its_line() -> None:
    inline = f'<FORMULA TYPE="INLINE"><EXPR>a{LT}b</EXPR></FORMULA>'
    outline = f'<FORMULA TYPE="OUTLINE"><EXPR>a{EQ}b</EXPR></FORMULA>'
    assert lines(f"<P>If {inline}, then <HT>c</HT>.</P>") == ["If a < b, then c."]
    assert lines(f"<P>k = {outline}.</P>") == ["k = a = b."]
    assert lines(f"<P><HT>where</HT> {outline}</P>") == ["where a = b"]
    assert lines(f"<ALINEA><P>One</P>{outline}<P>Two</P></ALINEA>") == ["One", "a = b", "Two"]
    assert lines(f"<ALINEA>{outline}{outline}</ALINEA>") == ["a = b", "a = b"]
    assert lines(f"<P>{inline}{inline}</P>") == ["a < b a < b"]


def test_a_formula_does_not_join_the_figures_and_words_beside_it() -> None:
    half, value = "<FORMULA>1<OVER/>2</FORMULA>", frac("I", "7,5")
    assert lines(f"<P>of 1{half}-2{half} % of GDP</P>") == ["of 1 1/2-2 1/2 % of GDP"]
    assert lines(f"<P>2 {half} %</P>") == ["2 1/2 %"]
    assert lines(f"<P>is <FORMULA>{value}</FORMULA>mm</P>") == ["is (I / 7,5) mm"]
    assert lines(f"<P>T<FORMULA>{value}</FORMULA></P>") == ["T (I / 7,5)"]
    assert lines("<P>a <FORMULA>B<IND>s</IND></FORMULA>and</P>") == ["a B_s and"]
    assert lines("<P>a <FORMULA>f = 1,</FORMULA>000</P>") == ["a f = 1,000"]
    assert lines("<P>WL(<FORMULA>F</FORMULA>)</P>") == ["WL(F)"]


@pytest.mark.parametrize(
    ("sentence", "text"),
    [
        # A displayed formula has a space on both sides, but for punctuation.
        ("as follows:{a = b}where a is", "as follows: a = b where a is"),
        ("est égal à{(x)}<HT>où</HT>", "est égal à (x) où"),
        ("({a = b}).", "(a = b)."),
        ("is{a = b}, so", "is a = b, so"),
        # One in the line keeps its place, but two words never become one.
        ("dan[iri = 1]en", "dan iri = 1 en"),
        ("suivante:[PRE]", "suivante: PRE"),
        ("WL([F])", "WL(F)"),
        ("a [f = 1,]000", "a f = 1,000"),
        # A displayed one also when it ends in a word, with a unit for example.
        ("{m = 5 kg}where m", "m = 5 kg where m"),
        # The publisher ends two formulas in the middle of a word.
        ("[<EXPR>D<IND>t</IND> is expressed i</EXPR>]n days", "D_t is expressed in days"),
        ("[<EXPR>D<IND>t</IND> is</EXPR>]t gleich", "D_t ist gleich"),
        ("[a + <HT TYPE='ITALIC'>Verw</HT>]wobei", "a + Verw wobei"),
        ("[a + <HT TYPE='ITALIC'>netto Verw</HT>]wobei", "a + netto Verw wobei"),
        ("[a = b]wobei", "a = b wobei"),
        ("um 6[1/2] Punkte", "um 6 1/2 Punkte"),
    ],
)
def test_a_formula_is_not_glued_to_the_words_around_it(sentence: str, text: str) -> None:
    for opening, kind in ("{", "OUTLINE"), ("[", "INLINE"):
        sentence = sentence.replace(opening, f'<FORMULA TYPE="{kind}">')
    assert lines(f"<P>{re.sub('[]}]', '</FORMULA>', sentence)}</P>") == [text]


@pytest.mark.parametrize(
    ("before", "content", "behind", "text"),
    [
        ("Use ", frac("a", "b"), "(1 + r)", "Use (a / b)(1 + r)"),
        ("Use ", frac("a", "b"), " (see 1)", "Use a / b (see 1)"),
        ("Use ", frac("a", "b"), "%.", "Use (a / b)%."),
        ("Use ", frac("a", "b"), "/2", "Use (a / b)/2"),
        ("Use ", frac("a", "b"), ", or", "Use a / b, or"),
        ("EUR/", frac("a", "b"), "", "EUR/(a / b)"),
        ("(1 + r)", frac("a", "b"), "", "(1 + r) (a / b)"),
        ("(", frac("a", "b"), ")", "(a / b)"),
        ("y / ", frac("a", "b"), "", "y / (a / b)"),
        ("y /\n        ", frac("a", "b"), "", "y / (a / b)"),
        ("y /<HT> </HT>", frac("a", "b"), "", "y / (a / b)"),
        ("y \u00f7 ", frac("a", "b"), "", "y \u00f7 (a / b)"),
        ("y / ", frac("1", "2"), "", "y / (1/2)"),
        (f"x = <FORMULA>y{DIV}</FORMULA>", frac("a", "b"), "", "x = y / (a / b)"),
        (f"x = <FORMULA>y{DIV}</FORMULA> ", frac("a", "b"), "", "x = y / (a / b)"),
        ("km/h ", frac("a", "b"), "", "km/h a / b"),
        # Its own brackets stay: they make it a factor, not a mixed number.
        ("5", "(1/2)", "", "5(1/2)"),
        ("5", bracket(frac("1", "2")), "", "5(1 / 2)"),
        ("is ", "(1/2)", "x", "is (1/2)x"),
        ("(1 + r)", frac("1", "2") + "x", "", "(1 + r) (1 / 2) x"),
        ("x = ", frac("1", "2"), "(1 + r)", "x = (1/2)(1 + r)"),
        ("EUR/", frac("1", "2"), "", "EUR/(1/2)"),
        ("2", frac("1", "2"), "(1 + r)", "2 1/2 (1 + r)"),
        ("2", frac("1", "2"), "%", "2 1/2%"),
        ("2", frac("1", "2") + "x", "", "2 1/2 x"),
        ("x", "b", "<NO.P>1.</NO.P>text", "x b 1. text"),
        ("x", frac("a", "b"), "<NOTE><P>n</P></NOTE>(y)", "x (a / b)(y)"),
    ],
)
def test_a_fraction_at_the_edge_of_a_formula(
    before: str, content: str, behind: str, text: str
) -> None:
    found = lines(f"<P>{before}<FORMULA TYPE='INLINE'>{content}</FORMULA>{behind}</P>")
    assert found == [text]


def test_a_number_in_front_of_a_fraction_that_starts_with_figures_stays() -> None:
    over = f"{frac('90', '360')}{PLUS}r"
    assert formula(f"P{EQ}100{frac(over, 'b')}") == "P = 100 ((90 / 360 + r) / b)"
    assert formula(f"100{frac(frac('1', '2'), 'b')}") == "100 ((1 / 2) / b)"
    assert formula(f"100<EXPR>{frac('1', '2')}<OVER/>b</EXPR>") == "100 ((1 / 2) / b)"


@pytest.mark.parametrize("words", ["3 own funds", "<EXPR>own funds</EXPR>"])
@pytest.mark.parametrize("bar", ["<EXPR>r<OVER/>{}</EXPR>", frac("r", "{}")])
def test_words_under_a_bar_are_not_the_start_of_the_next_word(bar: str, words: str) -> None:
    value = f"<FORMULA>{bar.format(words)}</FORMULA>"
    text = f"(r / ({re.sub('<[^>]*>', '', words)})) a"
    assert lines(f"<P>is {value}a</P>") == [f"is {text}"]
    assert lines(f"<P>is {value}<FORMULA>a</FORMULA></P>") == [f"is {text}"]
    # Nor does a word go on in the next formula.
    two = "<FORMULA>x is</FORMULA><FORMULA>t</FORMULA>"
    assert lines(f"<P>so {two}</P>") == ["so x is t"]


def test_a_slash_at_the_end_of_a_line_does_not_reach_the_next_line() -> None:
    value = f"<FORMULA>{frac('a', 'b')}</FORMULA>"
    assert lines(f"<ALINEA><P>x /</P><P> {value} is</P></ALINEA>") == ["x /", "a / b is"]


def test_two_formulas_in_a_row_are_two_factors() -> None:
    one, two = (f"<FORMULA>{frac(*parts)}</FORMULA>" for parts in ("ab", "cd"))
    assert lines(f"<P>is {one}{two}</P>") == ["is (a / b) (c / d)"]
    assert lines(f"<P>is {one}<FORMULA> = c</FORMULA></P>") == ["is a / b = c"]
    assert lines(f"<P>is <FORMULA>x = </FORMULA>{two}</P>") == ["is x = c / d"]


def test_a_formula_in_a_cell_a_list_a_note_and_a_number() -> None:
    one = f'<FORMULA TYPE="OUTLINE"><EXPR>a{EQ}{frac("b", "c")}</EXPR></FORMULA>'
    assert lines(f"<TBL><ROW><CELL>{one}</CELL><CELL>x</CELL></ROW></TBL>") == ["a = b / c | x"]
    item = f'<LIST TYPE="DASH"><ITEM><P>{one}</P></ITEM></LIST>'
    assert lines(f"<P>{item}</P>") == ["— a = b / c"]
    assert lines(f"<NP><NO.P>1.</NO.P><TXT>{one}</TXT></NP>") == ["1. a = b / c"]
    assert lines(f"<NP><NO.P>{one}<HT>in</HT></NO.P><TXT>x</TXT></NP>") == ["a = (b / c) in x"]
    assert render_notes(tree(f"<P>t<NOTE><P>{one}</P></NOTE></P>")) == (
        ["t"],
        ["a = b / c"],
    )
    noted = f"<P><FORMULA>a<NOTE><P>why</P></NOTE>{PLUS}b</FORMULA></P>"
    assert render_notes(tree(noted)) == (["a + b"], ["why"])
    # Read by itself, as the text between the articles is.
    assert lines(one) == ["a = b / c"]


def test_a_quotation_mark_in_a_formula_stays() -> None:
    quoted = '<QUOT.START CODE="00AB"/>a<QUOT.END CODE="00BB"/>'
    assert formula(f"<EXPR>{quoted}</EXPR>{EQ}b") == "«a» = b"


@pytest.mark.parametrize("text", ["10<EXPONENT>3</EXPONENT>", "10<IND LOC='SUP'>3</IND>"])
def test_the_signs_for_scripts_are_used_in_formulas_only(text: str) -> None:
    assert lines(f"<P>10<HT TYPE='SUP'>3</HT> or <FORMULA>{text}</FORMULA></P>") == ["103 or 10^3"]


@pytest.mark.parametrize(
    "content",
    [
        f"a{PLUS}" * 60_000,
        frac("a", "b") * 40_000,
        "x<IND>i</IND>" * 60_000,
        "a<OVER/>" * 60_000,
        "<EXPR>" * 300 + f"{frac('a', 'b')}{PLUS}" * 30_000 + "</EXPR>" * 300,
        "<IND>" * 120 + f"a{PLUS}" * 40_000 + "</IND>" * 120,
        "x<IND LOC='OVER'>—</IND>" * 40_000,
        "<IND/>" * 60_000 + "<IND LOC='OVER'>—</IND>" * 60_000,
    ],
)
def test_a_very_large_formula_takes_no_longer_than_its_size(content: str) -> None:
    element = tree(f"<P>one <FORMULA>{content}</FORMULA></P>")
    start = time.process_time()
    render(element)
    assert time.process_time() - start < 5


def test_many_formulas_in_one_paragraph_take_no_longer_than_their_number() -> None:
    element = tree(f"<P>{'<FORMULA TYPE="INLINE">a</FORMULA>' * 60_000}</P>")
    start = time.process_time()
    assert len(render(element)[0]) == 119_999
    assert time.process_time() - start < 5


@pytest.mark.parametrize(
    "level", ["<EXPR>{}<OVER/>b</EXPR>", "<ROOT/><HT>{}</HT>", f"{frac('{}', '2')}"]
)
def test_no_level_reads_all_that_is_inside_it_again(
    level: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = "<HT/>" * 5000
    for _ in range(100):
        content = level.replace("{}", content)
    looks = 0
    items_of = formulas._items_of

    def counted(element: ET.Element) -> list[str | ET.Element]:
        nonlocal looks
        looks += 1
        return items_of(element)

    monkeypatch.setattr(formulas, "_items_of", counted)
    formula(content)
    assert looks < 15_000


@pytest.mark.parametrize("empty", ["<FORMULA/>", "<HT/><FORMULA/>", "<FORMULA/> "])
def test_a_long_text_is_not_read_again_for_every_formula_behind_it(empty: str) -> None:
    text = "word " * 1_000_000
    start = time.process_time()
    assert lines(f"<P>{text}/ {empty * 50_000}<FORMULA>{frac('a', 'b')}</FORMULA></P>") == [
        f"{text}/ (a / b)"
    ]
    # Copying the text for each one is 250 GB, and takes over 5 seconds.
    assert time.process_time() - start < 2


# --- no character is lost ---------------------------------------------------------------- #

_TAGS = "EXPR HT FT FRACTION DIVIDEND DIVISOR IND EXPONENT SUM PRODUCT INTEGRAL UNDER OVER ROOT"
_TAGS += " DEGREE OVERLINE FUNCTION OP.CMP OP.MATH FMT.VALUE P MATRIX IE"
_ATTRIBUTES = {
    "EXPR": ("", 'TYPE="BRACKET"', 'TYPE="BAR"', 'TYPE="ANGLE"'),
    "IND": ("", 'LOC="SUB"', 'LOC="SUP"', 'LOC="OVER"'),
    "HT": ('TYPE="ITALIC"', 'TYPE="SUB"'),
    "OP.CMP": ('TYPE="EQ"', 'TYPE="NO"'),
    "OP.MATH": ('TYPE="MINUS"', 'TYPE="NO"'),
}


@pytest.mark.parametrize("seed", range(10))
def test_every_word_of_any_formula_is_in_the_text_once(seed: int) -> None:
    rng = random.Random(seed)  # noqa: S311 - a test
    for _ in range(300):
        count = 0

        def word() -> str:
            nonlocal count
            count += 1
            return f" w{count:03}q " if rng.random() < 0.5 else f"w{count:03}q"

        def content(depth: int) -> str:
            parts = [word()] if rng.random() < 0.4 else []
            for _ in range(rng.choice((0, 1, 2, 3)) if depth else 0):
                tag = rng.choice(_TAGS.split())
                kind = rng.choice(_ATTRIBUTES.get(tag, ("",)))
                parts.append(f"<{tag} {kind}>{content(depth - 1)}</{tag}>")
                if rng.random() < 0.3:
                    parts.append(word())
            return "".join(parts)

        xml = f"<P>{word()}<FORMULA>{content(4)}</FORMULA>{word()}<NO.P>{word()}</NO.P>{word()}</P>"
        found = re.findall(r"w\d{3}q", " ".join(lines(xml)))
        assert sorted(found) == [f"w{n:03}q" for n in range(1, count + 1)], xml


# --- the order of calculation ------------------------------------------------------------- #

_VALUES = {"a": 2.5, "b": 3.25, "x": 1.75, "r": 0.4, "x_i": 5.5, "b_(i + 1)": 0.7}
_NAMES = {
    "a": "a",
    "b": "<HT TYPE='ITALIC'>b</HT>",
    "x": "x",
    "r": "r",
    "x_i": "x<IND>i</IND>",
    "b_(i + 1)": f"b<IND>i{PLUS}1</IND>",
}


class _Formulas:
    """Random formulas, each with its value as a reader of the paper computes it."""

    def __init__(self, seed: int) -> None:
        self.random = random.Random(seed)  # noqa: S311 - a test

    def sum(self, depth: int) -> tuple[str, float]:
        xml, value = self.product(depth)
        if self.random.random() < 0.2:
            xml, value = f"{MINUS}{xml}", -value
        for _ in range(self.random.choice((0, 0, 1, 2))):
            sign = self.random.choice((PLUS, MINUS))
            other, amount = self.product(depth)
            xml, value = f"{xml}{sign}{other}", value + (amount if sign == PLUS else -amount)
        return xml, value

    def product(self, depth: int) -> tuple[str, float]:
        xml, value = self.factor(depth)
        for _ in range(self.random.choice((0, 0, 1, 2))):
            other, amount = self.factor(depth)
            sign = self.random.choice((TIMES, DOT, DIV, "", ""))
            if sign == DIV:
                if not amount:
                    continue
                value /= amount
            else:
                value *= amount
            # Two names or figures beside each other would be one, also on paper.
            if not sign and _touch(xml, other):
                sign = TIMES
            xml = f"{xml}{sign}{other}"
            if self.random.random() < 0.3:
                xml = f"<EXPR>{xml}</EXPR>"
            if sign == DIV:
                break  # what a sign for division covers is not clear when more follows
        return xml, value

    def factor(self, depth: int) -> tuple[str, float]:
        kind = self.random.randrange(12) if depth else self.random.randrange(4)
        if kind < 2:
            number = self.random.randint(1, 12)
            if self.random.random() < 0.2:
                return f"{number}%", number / 100
            return str(number), float(number)
        if kind == 2:
            name = self.random.choice(list(_NAMES))
            return _NAMES[name], _VALUES[name]
        if kind == 3:
            whole, over, under = (self.random.randint(1, 9) for _ in range(3))
            older = f"<EXPR>{over}<OVER/>{under}</EXPR>"
            part = self.random.choice((frac(str(over), str(under)), older))
            return f"{whole}{part}", whole + over / under
        inside, value = self.sum(depth - 1)
        if kind in (4, 5):
            return bracket(inside, self.random.choice(("BRACKET", "SQBRACKET"))), value
        if kind == 6:
            if 'TYPE="BAR"' in inside:  # which bar closes which is not clear, also on paper
                return bracket(inside), value
            return bracket(inside, "BAR"), abs(value)
        if kind == 7:
            exponent = self.random.randint(2, 3)
            return f"{bracket(inside)}<EXPONENT>{exponent}</EXPONENT>", value**exponent
        if kind == 8:
            square = f"{bracket(inside)}<EXPONENT>2</EXPONENT>"
            root = self.random.choice(("<ROOT><EXPR>{}</EXPR></ROOT>", "<ROOT/><EXPR>{}</EXPR>"))
            return root.format(square), abs(value)
        return self.fraction(inside, value, depth)

    def fraction(self, over: str, value: float, depth: int) -> tuple[str, float]:
        under, amount = self.sum(depth - 1)
        if not amount:
            return bracket(over), value
        form = self.random.randrange(3)
        if form == 0 and "<OVER/>" not in over + under:
            return f"<EXPR>{over}<OVER/>{under}</EXPR>", value / amount
        if form == 1:
            return f"<EXPR><EXPR>{over}</EXPR><OVER/><EXPR>{under}</EXPR></EXPR>", value / amount
        return frac(over, under), value / amount


_OF_FIGURES = re.compile(r"<FRACTION><DIVIDEND>\d+</DIVIDEND><DIVISOR>\d+</DIVISOR></FRACTION>")


def _touch(one: str, other: str) -> bool:
    """Whether two factors would run together: two names, or a figure behind anything."""
    end = "" if one.endswith(("</EXPONENT>", "</IND>")) else re.sub("<[^>]*>", "", one)[-1:]
    if other.startswith("<FRACTION>") and not _OF_FIGURES.match(other):
        return False
    begin = re.sub("<[^>]*>", "", other)[:1]
    figures = end.isdigit() and other.startswith(("<FRACTION>", "<EXPR>"))
    words = begin.isalnum() and end.isalnum() and not (end.isdigit() and begin.isalpha())
    return words or figures


class _Reader:
    """Calculates a line as a reader would: signs of the same rank from left to right, and
    what stands beside each other multiplied."""

    _TOKEN = re.compile(
        r"\s*(\d+ \d+/\d+|\d+/\d+|\d+|[a-z](?:_[a-z]|_\([^)]*\))?|\^\d|\S)", re.ASCII
    )

    def __init__(self, text: str) -> None:
        self.tokens: list[str] = [*self._TOKEN.findall(text), ""]
        self.place = 0
        self.in_bars = False

    def value(self) -> float:
        value = self.sum()
        assert self.tokens[self.place] == "", self.tokens[self.place :]
        return value

    def _take(self) -> str:
        self.place += 1
        return self.tokens[self.place - 1]

    def sum(self) -> float:
        value = 0.0
        sign = self._take() if self.tokens[self.place] == "−" else "+"
        while True:
            value += -self.product() if sign == "−" else self.product()
            if self.tokens[self.place] not in ("+", "−"):
                return value
            sign = self._take()

    def product(self) -> float:
        value = self.factor()
        ends = ("", "+", "−", ")", "]", *("|" if self.in_bars else ()))
        while (token := self.tokens[self.place]) not in ends:
            if token in "×·/÷":
                self._take()
            value = value / self.factor() if token in "/÷" else value * self.factor()
        return value

    def factor(self) -> float:
        token = self._take()
        if token == "−":
            return -self.factor()
        if token in "([|":
            outside, self.in_bars = self.in_bars, token == "|"
            value = self.sum()
            self.in_bars = outside
            assert self._take() == {"(": ")", "[": "]", "|": "|"}[token]
            value = abs(value) if token == "|" else value
        elif token == "√":
            return math.sqrt(self.factor())
        elif token[0].isdigit():
            whole, _, part = token.rpartition(" ")
            over, _, under = part.partition("/")
            value = float(whole or 0) + int(over) / int(under or 1)
        else:
            value = _VALUES[token]
        while self.tokens[self.place][:1] in ("^", "%") and self.tokens[self.place]:
            token = self._take()
            value = value / 100 if token == "%" else value ** int(token[1:])
        return value


def _same(text: str, value: float) -> bool:
    return math.isclose(_Reader(text).value(), value, rel_tol=1e-6, abs_tol=1e-6)


def _all_figures(xml: str) -> list[str]:
    """Every figure in it. The value alone does not show a term that is gone on both sides."""
    return sorted(re.findall(r"\d", re.sub("<[^>]*>", "", xml)))


@pytest.mark.parametrize("seed", range(20))
def test_the_line_has_the_value_of_the_formula(seed: int) -> None:
    formulas = _Formulas(seed)
    for _ in range(200):
        xml, value = formulas.sum(4)
        text = formula(xml)
        assert _same(text, value), (xml, text)
        assert _all_figures(text) == _all_figures(xml), (xml, text)


@pytest.mark.parametrize("seed", range(10))
def test_both_sides_of_an_equation_keep_their_value(seed: int) -> None:
    formulas = _Formulas(seed)
    for _ in range(100):
        sides = [formulas.sum(2) for _ in range(3)]
        equals = formulas.random.choice((EQ, "=", " = "))
        xml = f"<EXPR>{equals.join(xml for xml, _ in sides)}</EXPR>"
        found = formula(xml).split("=")
        assert _all_figures("".join(found)) == _all_figures(xml), (xml, found)
        assert all(_same(t, v) for t, (_, v) in zip(found, sides, strict=True)), (xml, found)


@pytest.mark.parametrize("seed", range(20))
def test_a_fraction_keeps_its_value_among_the_words_beside_it(seed: int) -> None:
    formulas = _Formulas(seed)
    choice = formulas.random.choice
    fronts = [("", 1.0), ("x", 1.75), ("(1 + r)", 1.4), ("7", 7.0), ("[a]", 2.5), ("5%", 0.05)]
    behinds = [("", 1.0), ("x", 1.75), ("(1 + r)", 1.4), ("%", 0.01), ("/b", 1 / 3.25)]
    for _ in range(100):
        front, value = choice(fronts)
        divided = bool(front) and choice((True, False, False))
        parts = []
        for number in range(choice((1, 1, 2))):
            over, under = formulas.sum(1), formulas.sum(1)
            if not under[1]:
                under = ("b", 3.25)
            if math.isclose(over[1], -2.5):
                over = ("b", 3.25)
            # Names, as figures behind a figure are a mixed number.
            content = frac(f"{over[0]}{PLUS}a", under[0])
            amount = (over[1] + 2.5) / under[1]
            if choice((True, False, False)):
                content, amount = choice(((f"({content})", amount), ("(3/8)", 0.375)))
            value = value / amount if divided and number == 0 else value * amount
            if choice((True, False)):
                content, value = f"{content}{TIMES}b", value * 3.25
            parts.append(f'<FORMULA TYPE="{choice(("INLINE", "OUTLINE"))}">{content}</FORMULA>')
        # `7/x%` is not clear on paper either.
        behind, amount = choice([one for one in behinds if not (divided and one[0] == "%")])
        slash = choice(("/", " / ", "/ ", " \u00f7 ", f"<FORMULA>{DIV}</FORMULA>"))
        xml = f"<P>{front}{slash if divided else ''}{''.join(parts)}{behind}</P>"
        (text,) = lines(f"<P><HT>.</HT>{xml[3:]}")
        assert _same(text.lstrip("."), value * amount), (xml, text)
        assert _all_figures(text) == _all_figures(xml), (xml, text)

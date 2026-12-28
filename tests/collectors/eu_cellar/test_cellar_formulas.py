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
        ("d<IND>PM<FMT.VALUE>2,5</FMT.VALUE></IND>", "d_PM2,5"),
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
        ("<ROOT><EXPR>n</EXPR></ROOT>", "√(n)"),
        (f"<ROOT><EXPR>a{PLUS}b</EXPR></ROOT>c", "√(a + b) c"),
        ("<ROOT><DEGREE>3</DEGREE><EXPR>x</EXPR></ROOT>", "√[3](x)"),
        (frac("a", "<ROOT><EXPR>n</EXPR></ROOT>"), "a / √(n)"),
        (f"<ROOT><EXPR>{frac('m', '8')}</EXPR></ROOT>", "√(m / 8)"),
        ("s = <ROOT/>v", "s = √v"),
        ("U = <ROOT/><EXPR>a + b</EXPR>", "U = √(a + b)"),
        # A ROOT with words only holds the degree: M = 2E / V², so V = √(1170 / M).
        ("V = <ROOT>2</ROOT><EXPR>1170<OVER/>M</EXPR>", "V = √[2](1170 / M)"),
        ("<OVERLINE>x</OVERLINE>", "overline(x)"),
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


# --- the order of calculation ------------------------------------------------------------- #


class _Formulas:
    """Random formulas of numbers, each with its value as a reader of the paper computes it."""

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
            sign = self.random.choice((TIMES, DOT, DIV, ""))
            if sign == DIV:
                if not amount:
                    continue
                value /= amount
            else:
                value *= amount
            # Two figures beside each other would be one number, also on paper.
            if not sign and (xml[-1].isdigit() or other[0].isdigit()):
                sign = TIMES
            xml = f"{xml}{sign}{other}"
            if self.random.random() < 0.3:
                xml = f"<EXPR>{xml}</EXPR>"
            if sign == DIV:
                break  # what a sign for division covers is not clear when more follows
        return xml, value

    def factor(self, depth: int) -> tuple[str, float]:
        kind = self.random.randrange(8) if depth else 0
        if kind < 3:
            number = self.random.randint(1, 12)
            return str(number), float(number)
        over, value = self.sum(depth - 1)
        if kind == 3:
            return bracket(over, self.random.choice(("BRACKET", "SQBRACKET"))), value
        if kind == 4:
            exponent = self.random.randint(2, 3)
            power = f"<EXPONENT>{exponent}</EXPONENT>"
            return f"{bracket(over)}{power}", value**exponent
        if kind == 5:
            return f"<ROOT><EXPR>{bracket(over)}<EXPONENT>2</EXPONENT></EXPR></ROOT>", abs(value)
        under, amount = self.sum(depth - 1)
        if not amount:
            return over if over.isdigit() else bracket(over), value
        if kind == 6:
            return frac(over, under), value / amount
        return f"<EXPR><EXPR>{over}</EXPR><OVER/><EXPR>{under}</EXPR></EXPR>", value / amount


def _calculated(text: str) -> float:
    for sign, code in (("−", "-"), ("×", "*"), ("·", "*"), ("^", "**"), ("[", "("), ("]", ")")):
        text = text.replace(sign, code)
    text = re.sub(r"(?<=[\d)])\s*(?=[(√])|(?<=\))\s*(?=\d)", "*", text).replace("√", "sqrt")
    return float(eval(text, {"sqrt": math.sqrt}))  # noqa: S307 - our own digits and signs


@pytest.mark.parametrize("seed", range(20))
def test_the_line_has_the_value_of_the_formula(seed: int) -> None:
    formulas = _Formulas(seed)
    for _ in range(200):
        xml, value = formulas.sum(4)
        text = formula(xml)
        assert math.isclose(_calculated(text), value, rel_tol=1e-6, abs_tol=1e-6), (xml, text)

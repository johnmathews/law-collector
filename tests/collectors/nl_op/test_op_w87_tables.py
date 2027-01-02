"""W87: in every table a value stands behind as many separators as columns before it."""

import pytest

from lawc.collectors.base import ParseError
from lawc.collectors.nl_bwb._xml import read_xml
from lawc.collectors.nl_op.publication import _row
from lawc.collectors.nl_op.tables import MAX_COLUMNS, MAX_EMPTY, place_cells

THREE = '<colspec colname="a"/><colspec colname="b"/><colspec colname="c"/>'


def rows(inner: str, specs: str = THREE) -> list[str]:
    xml = f"<body><table><tgroup>{specs}{inner}</tgroup></table></body>"
    body = read_xml(xml.encode(), "table")
    place_cells(body)
    return [_row(row) for row in body.iter("row")]


def cell(text: str, **places: str) -> str:
    return f"<entry {' '.join(f'{k}="{v}"' for k, v in places.items())}>{text}</entry>"


def tbody(*lines: str) -> str:
    return "<tbody>" + "".join(f"<row>{line}</row>" for line in lines) + "</tbody>"


@pytest.mark.parametrize(
    ("row", "text"),
    [
        (cell("") + cell("2") + cell("3"), "| 2 | 3"),
        (cell("1") + cell("") + cell("3"), "1 |  | 3"),
        (cell("1") + cell("") + cell(""), "1"),
        (cell("") + cell(" ") + cell(""), ""),
        # A cell that the file leaves out, and one that spans two columns.
        (cell("1", colname="a") + cell("3", colname="c"), "1 |  | 3"),
        (cell("1", namest="a", nameend="b") + cell("3", colname="c"), "1 |  | 3"),
        (cell("1", namest="a", nameend="b") + cell("3"), "1 |  | 3"),
        # A name that no column has, and a place that is taken: the next free one.
        (cell("1", colname="x") + cell("2"), "1 | 2"),
        (cell("1", colname="b") + cell("2", colname="a"), " | 1 | 2"),
    ],
)
def test_a_value_stands_in_its_column(row: str, text: str) -> None:
    [found] = rows(tbody(row))
    assert found.strip() == text.strip()
    assert found.count("|") == text.count("|")


def test_a_high_cell_keeps_its_place_in_the_rows_below() -> None:
    assert rows(
        tbody(
            cell("1", morerows="2") + cell("2") + cell("3"),
            cell("2") + cell("3"),
            cell("2", colname="b"),
            cell("1") + cell("2"),
        )
    ) == ["1 | 2 | 3", " | 2 | 3", " | 2", "1 | 2"]


def test_a_high_cell_ends_with_its_part_of_the_table() -> None:
    head = f"<thead><row>{cell('kop', morerows='5')}{cell('2')}</row></thead>"
    assert rows(head + tbody(cell("1") + cell("2"))) == ["kop | 2", "1 | 2"]


def test_spans_by_name_and_columns_by_number() -> None:
    specs = (
        '<colspec colnum="1" colname="a"/><colspec colnum="3" colname="c"/>'
        '<spanspec spanname="wide" namest="a" nameend="c"/>'
    )
    line = cell("breed", spanname="wide") + cell("4")
    assert rows(tbody(line, cell("3", colname="c")), specs) == ["breed |  |  | 4", " |  | 3"]


def test_a_table_inside_a_cell_keeps_its_words() -> None:
    inner = "<entrytbl><tbody><row><entry>x</entry><entry>y</entry></row></tbody></entrytbl>"
    assert rows(tbody(cell("1") + inner))[0] == "1 | x y"


@pytest.mark.parametrize("value", [str(MAX_COLUMNS + 1), "9" * 5000])
def test_an_impossible_size_is_refused(value: str) -> None:
    with pytest.raises(ParseError, match=r"over .* columns"):
        rows(tbody(cell("1")), f'<colspec colname="a" colnum="{value}"/>')


def test_empty_rows_under_many_high_cells_are_refused() -> None:
    """Each row would copy the whole list of covered columns."""
    high = cell("x", morerows="999999999") * MAX_COLUMNS
    with pytest.raises(ParseError, match="empty places"):
        rows(tbody(high, *[""] * (MAX_EMPTY // MAX_COLUMNS + 1)))


def test_a_cell_may_be_higher_than_a_table_is_wide() -> None:
    lines = rows(tbody(cell("hoog", morerows=str(MAX_COLUMNS + 1)) + cell("1"), cell("2")))
    assert lines == ["hoog | 1", " | 2"]


def test_more_columns_than_a_table_can_have_are_refused() -> None:
    with pytest.raises(ParseError, match=r"over .* columns"):
        rows(tbody(cell("1")), "<colspec/>" * (MAX_COLUMNS + 1))


def test_many_rows_that_claim_many_columns_are_refused_before_they_fill_the_memory() -> None:
    specs = f'<colspec colname="a"/><colspec colname="z" colnum="{MAX_COLUMNS}"/>'
    line = cell("x", colname="z")
    with pytest.raises(ParseError, match="empty places"):
        rows(tbody(*[line] * (MAX_EMPTY // (MAX_COLUMNS - 1) + 1)), specs)
    wide = cell("x", namest="a", nameend="z", morerows="3")
    with pytest.raises(ParseError, match="empty places"):
        rows(tbody(*[wide] * (MAX_EMPTY // (MAX_COLUMNS - 1) + 1)), specs)

"""The place of each value in a table (W87). Pure.

A row's text joins its cells with ` | `, so a value is in the column that its separators
count. A file leaves out the cells that a wide or a high cell covers, and a row may name the
columns of its cells. `place_cells` writes its column on each cell, and `row_text` writes the
row with a separator for every column before a value.
"""

from collections.abc import Iterator
from typing import TYPE_CHECKING
from xml.etree.ElementTree import Element

from lawc.collectors.base import ParseError

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

CELLS = frozenset({"entry", "entrytbl"})
MAX_COLUMNS = 1000
"""More than any real table has."""
MAX_EMPTY = 2_000_000
"""The most places without a cell in one publication. A few bytes can claim a thousand columns
in every row, so a file without a limit could fill the memory with separators."""
_PLACE = " place"
"""The attribute for a cell's column. No file can have one with a space in its name."""


def place_cells(body: Element) -> None:
    """Write on each cell of every table in `body` the column it starts in, from 1."""
    empty = 0
    for group in body.iter("tgroup"):
        columns = _columns(group)
        spans = {
            span.get("spanname", ""): (span.get("namest", ""), span.get("nameend", ""))
            for span in group.findall("spanspec")
        }
        for part in group:
            if part.tag in ("thead", "tbody", "tfoot"):
                own = _columns(part) or columns
                covered: dict[int, int] = {}
                for row in _rows(part):
                    covered, added = _place(row, own, spans, covered)
                    empty += added
                    if empty > MAX_EMPTY:
                        msg = f"the tables of the publication have over {MAX_EMPTY:,} empty places"
                        raise ParseError(msg)


def row_text(row: Element, text_of: "Callable[[Element], str]") -> str:
    """The row's values, each behind as many ` | ` as there are columns before it. The empty
    places behind the last value go. A cell without a place (a row outside a table) is next."""
    parts: list[str] = []
    for cell in row:
        if cell.tag not in CELLS:
            continue
        place = int(cell.get(_PLACE, len(parts) + 1))
        parts += [""] * (place - 1 - len(parts))
        parts.append(text_of(cell))
    while parts and not parts[-1]:
        parts.pop()
    return " | ".join(parts)


def _rows(part: Element) -> Iterator[Element]:
    """The rows of one part of a table, without those of a table inside a cell."""
    for child in part:
        if child.tag == "row":
            yield child
        elif isinstance(child.tag, str) and child.tag not in ("table", "tgroup", *CELLS):
            yield from _rows(child)


def _number(value: str | None) -> int | None:
    value = (value or "").strip()
    if not (value.isascii() and value.isdigit()):
        return None
    if len(value) > len(str(MAX_COLUMNS)) or int(value) > MAX_COLUMNS:
        msg = f"a table of the publication has a cell over {value[:20]} columns"
        raise ParseError(msg)
    return int(value)


def _columns(group: Element) -> dict[str, int]:
    """Column name -> its place, from 1."""
    columns: dict[str, int] = {}
    place = 0
    for spec in group.findall("colspec"):
        place = max(place + 1, _number(spec.get("colnum")) or 0)
        _number(str(place))  # more columns than a table can have
        columns.setdefault(spec.get("colname") or f"\0{place}", place)
    return columns


def _place(
    row: Element,
    columns: "Mapping[str, int]",
    spans: "Mapping[str, tuple[str, str]]",
    covered: "Mapping[int, int]",
) -> tuple[dict[int, int], int]:
    """Place the row's cells. `covered` and the first result: column -> the rows below that a
    high cell still covers. The second: how many places of the row have no cell, those included that
    a high cell covers behind the row's last one."""
    below = {column: rows - 1 for column, rows in covered.items() if rows > 1}
    end = cells = 0
    for cell in row:
        if cell.tag not in CELLS:
            continue
        cells += 1
        first, last = spans.get(cell.get("spanname", ""), ("", ""))
        first = cell.get("namest") or first or cell.get("colname") or ""
        last = cell.get("nameend") or last
        start = columns.get(first, 0)
        if start <= end:  # no name, or a place that is taken: the next free one
            start = end + 1
            while covered.get(start):
                start += 1
        end = max(start, columns.get(last, 0))
        cell.set(_PLACE, str(start))
        high = (cell.get("morerows") or "").strip()
        if high.isascii() and high.isdigit():
            below |= dict.fromkeys(range(start, end + 1), int(high[:9]))
    return below, max(end, max(covered, default=0)) - cells

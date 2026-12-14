"""CELLAR's XHTML rendering: the fallback when a language has no Formex.

The OJ and consolidated texts in XHTML mark their structure with ELI subdivision ids:
`<div class="eli-subdivision" id="art_1">`, `rct_1` for a recital, `anx_II` for an
annex. Those ids are the provision paths, the same the Formex reader gives. The text
outside them (title, citations, final formula, a short notice) goes to `txt`. Page
furniture is left out: the OJ header table (`oj-hd-*`), a consolidation's reference line
and disclaimer, and the amendment markers (`►B`, `►M1`, `◄`). The plain DOCTYPE is
allowed; an ENTITY is not (`_xml.read_xml`).
"""

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass

from lawc.collectors.base import ParseError
from lawc.collectors.eu_cellar._xml import local, read_xml
from lawc.collectors.eu_cellar.text import Units, collapse

_UNIT_ID = re.compile(r"^(art|rct|anx)_([^.]+)$")
_MARKERS = re.compile(r"[►▼◄](?:[A-Z]+\d*)?")
_SKIP_TAGS = frozenset({"head", "script", "style", "img", "hr", "col", "colgroup"})
_SKIP_CLASSES = ("oj-hd-", "reference", "disclaimer", "arrow", "separator", "modref")
_INLINE = frozenset(
    {"span", "a", "em", "strong", "i", "b", "u", "sup", "sub", "abbr", "q", "code", "br"}
)
_BLOCK_HEAD = ("eli-title", "sti-art", "stitle-article")
_TITLE_ART = ("ti-art", "title-article")


@dataclass(slots=True)
class XhtmlText:
    """What the XHTML says: its language (when it states one), title and provisions."""

    language: str | None
    title: str | None
    units: Units


def _classes(element: ET.Element) -> str:
    return element.get("class") or ""


def _skipped(element: ET.Element) -> bool:
    if local(element.tag) in _SKIP_TAGS:
        return True
    classes = _classes(element).split()
    return any(c.startswith(_SKIP_CLASSES) for c in classes)


def _lines(element: ET.Element) -> list[str]:
    """Text lines: one per paragraph, list item, heading or table row."""
    lines: list[str] = []
    buffer: list[str] = []

    def newline() -> None:
        line = collapse(_MARKERS.sub("", "".join(buffer)))
        buffer.clear()
        if line:
            lines.append(line)

    def walk(node: ET.Element) -> None:
        tag = local(node.tag)
        if _skipped(node):
            buffer.append(node.tail or "")
            return
        if tag == "tr":
            newline()
            cells = [collapse(_MARKERS.sub("", " ".join(_lines(cell)))) for cell in node]
            row = " | ".join(cell for cell in cells if cell)
            if row:
                lines.append(row)
            buffer.append(node.tail or "")
            return
        # `div.inline-element` continues the line of the number before it (`1.`)
        inline = tag in _INLINE or "inline-element" in _classes(node).split()
        if not inline:
            newline()
        buffer.append(" " if tag == "br" else node.text or "")
        for child in node:
            walk(child)
        if not inline:
            newline()
        buffer.append(node.tail or "")

    buffer.append(element.text or "")
    for child in element:
        walk(child)
    newline()
    return lines


def _has_units(element: ET.Element) -> bool:
    return any(
        _UNIT_ID.match(child.get("id") or "") or _has_units(child)
        for child in element
        if not _skipped(child)
    )


def _unit(element: ET.Element, kind: str, number: str, units: Units) -> None:
    heading: str | None = None
    body: list[str] = []
    for child in element:
        classes = _classes(child)
        if kind == "art" and any(marker in classes for marker in _BLOCK_HEAD):
            heading = " ".join(_lines(child)) or None
            continue
        if kind == "art" and any(marker in classes for marker in _TITLE_ART):
            continue
        if _skipped(child):
            continue
        body += _lines(child)
    units.add(kind, number, heading, body, [])


def _walk(element: ET.Element, units: Units) -> None:
    for child in element:
        if _skipped(child):
            continue
        match = _UNIT_ID.match(child.get("id") or "")
        if match is not None:
            _unit(child, match.group(1), match.group(2), units)
        elif _has_units(child):
            _walk(child, units)
        else:
            units.text(_lines(child), [])


def read_xhtml(body: bytes) -> XhtmlText:
    """Read CELLAR's XHTML into its language, title and provisions."""
    root = read_xml(body, "XHTML", allow_doctype=True)
    if local(root.tag) != "html":
        msg = f"not XHTML (root element {root.tag!r})"
        raise ParseError(msg)
    namespace = root.tag[: -len("html")]
    page = root.find(f"{namespace}body")
    if page is None:
        msg = "the XHTML has no body"
        raise ParseError(msg)
    language: str | None = None
    for paragraph in page.iter(f"{namespace}p"):
        classes = _classes(paragraph)
        text = collapse("".join(paragraph.itertext()))
        if "oj-hd-lg" in classes and text:
            language = text
            break
        if "reference" in classes.split() and text.count("—") >= 2:
            language = text.split("—")[1].strip()
            break
    container = next(
        (div for div in page.iter(f"{namespace}div") if "eli-container" in _classes(div)), page
    )
    title_element = next(
        (div for div in container.iter(f"{namespace}div") if "eli-main-title" in _classes(div)),
        None,
    )
    title = " ".join(_lines(title_element)) if title_element is not None else None
    units = Units()
    _walk(container, units)
    return XhtmlText(language, title or None, units)

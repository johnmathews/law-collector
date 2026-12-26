"""CELLAR's XHTML rendering: the fallback when a language has no Formex.

The OJ and consolidated texts in XHTML mark their structure with ELI subdivision ids:
`<div class="eli-subdivision" id="art_1">`, `rct_1` for a recital, `anx_II` for an
annex. Those ids are the provision paths, the same the Formex reader gives. The text
outside them (title, citations, final formula, a short notice) goes to `txt`.

An OJ page can hold several documents: the act, then each annex, protocol or agreement in
an `eli-container` of its own. The first is the act. Each later one becomes one provision:
`anx_<n>` for an annex, by its own number, and `doc_<n>` for any other, by its place on the
page, so a protocol never takes an annex's number (W47).

Page furniture is left out: the OJ header table (`oj-hd-*`, `hd-*` on pages of before
about 2013), a consolidation's reference line
and disclaimer, and the amendment markers (`►B`, `►M1`, `◄`). The plain DOCTYPE is
allowed; an ENTITY is not (`_xml.read_xml`).
"""

import re
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from dataclasses import dataclass

from lawc.collectors.base import ParseError
from lawc.collectors.eu_cellar._xml import local, read_xml
from lawc.collectors.eu_cellar.text import Units, collapse

MAX_BYTES = 40 * 1024 * 1024
"""Above the largest page accepted (35 MB): a page of few elements and much text passes the
element bound, and its text costs many times its size to read (eu-cellar.md §5)."""
_UNIT_ID = re.compile(r"^(art|rct|anx)_([^.]+)$")
_MARKERS = re.compile(r"[►▼◄](?:[A-Z]+\d*)?")
_SKIP_TAGS = frozenset({"head", "script", "style", "img", "hr", "col", "colgroup"})
_SKIP_CLASSES = ("oj-hd-", "hd-", "reference", "disclaimer", "arrow", "separator", "modref")
_INLINE = frozenset(
    {"span", "a", "em", "strong", "i", "b", "u", "sup", "sub", "abbr", "q", "code", "br"}
)
_BLOCK_HEAD = ("eli-title", "sti-art", "stitle-article")
_TITLE_ART = ("ti-art", "title-article")
_CONTAINER = "eli-container"
_MAIN_TITLE = "eli-main-title"
_DOC_TITLE = "oj-doc-ti"
# An annex's title, in the four languages: the annex word, then its number or letter and its
# part. `ANNEXE A L'ACCORD` is "annex to the agreement", and `ANNEX 3 a list` has no part a.
_ANNEX_TITLE = re.compile(
    r"""(?i:annexe?|anhang|bijlage)\s+
    (?:N(?:[ORor](?:\.\s*|\s+)|[.°º]\s*))?
    (?!A\s+(?i:l['\u2019]|las?\s|les?\s))
    (?P<number>(?:[IVX]+|\d+)[a-h]\b|[IVXLCDM]+|\d+|[A-Z])
    (?:
        \s?\((?P<bracket>[A-Za-z])\)                               # II(a), II (A)
        |\s(?P<half>[A-Za-z])\)                                    # II a)
        |(?P<hyphen>(?:-(?:[A-Z]|\d{1,2})\b)+)                     # 2-A, 7-A-1
        |\s(?P<space>[B-Zb-z](?=\s|$)                              # III B
            |[Aa](?=\s*$|\s+(?i:to|of|du|des|zu[mr]?|bij|van)\s))  # III A
    )?
    (?=[\s:.,()\u2013-]|$)""",
    re.VERBOSE,
)
# A letter in the id can be the end of a plural (`BIJLAGEN` is `anx_N`), so only a number.
_ANNEX_ID = re.compile(r"(?:^|\.)anx_\s*([IVX]+|\d+)$")
# The foot of an OJ page, outside its documents: the page's own ELI and the ISSN.
_FOOTER = re.compile(r"(?:ELI: https?://\S+|ISSN \d{4}-\d{3}[\dX]\b.*)$")
_HEADER_LANGUAGE = frozenset({"oj-hd-lg", "hd-lg"})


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


def _run(text: str | None) -> ET.Element:
    """An empty block that starts with `text`: its children are read as one run."""
    run = ET.Element("div")
    run.text = text
    return run


def _without(element: ET.Element, left_out: Iterable[ET.Element]) -> list[str]:
    """The element's lines, its own text and every tail included, but not the children in
    `left_out`; each of those ends a line."""
    run = _run(element.text)
    out = {id(child) for child in left_out}
    for child in element:
        if id(child) in out:
            gap = ET.SubElement(run, "div")
            gap.tail = child.tail
        else:
            run.append(child)
    return _lines(run)


def _states_only(line: str, number: str) -> bool:
    """Whether an article line says no more than the number in the path: `Article 5` for
    `art_5`, `Artikel 1.1` for `art_1_1`. Any other line (`Article 5 (SAA Article 8)`,
    `Final provisions`) is text."""
    word, *rest = line.lower().split() or [""]
    stated = "".join(rest).replace(".", "_")
    return word.startswith("art") and stated in (
        (number.lower(), "premier") if number == "1" else (number.lower(),)
    )


def _unit(element: ET.Element, kind: str, number: str, units: Units) -> None:
    headings: list[str] = []
    left_out: list[ET.Element] = []
    for child in element:
        classes = _classes(child)
        if kind == "art" and any(marker in classes for marker in _BLOCK_HEAD):
            headings += _lines(child)
            left_out.append(child)
        elif (
            kind == "art"
            and any(marker in classes for marker in _TITLE_ART)
            and _states_only(" ".join(_lines(child)), number)
        ):
            left_out.append(child)
    units.add(kind, number, " ".join(headings) or None, _without(element, left_out), [])


def _walk(element: ET.Element, units: Units) -> None:
    """The units in an element, and the text around them, in order."""
    run = _run(element.text)
    for child in element:
        match = None if _skipped(child) else _UNIT_ID.match(child.get("id") or "")
        if match is None and (_skipped(child) or not _has_units(child)):
            run.append(child)
            continue
        units.text(_lines(run), [])
        if match is not None:
            _unit(child, match.group(1), match.group(2), units)
        else:
            _walk(child, units)
        run = _run(child.tail)
    units.text(_lines(run), [])


def _is_container(element: ET.Element) -> bool:
    return local(element.tag) == "div" and _CONTAINER in _classes(element).split()


class _Page:
    """The documents of a page, each in a container, and the text around them, in order. A
    container inside another is part of it; a page without one is one document."""

    def __init__(self, page: ET.Element, units: Units) -> None:
        self.units = units
        self.containers = 0
        self.title: str | None = None
        if any(_is_container(element) for element in page.iter()):
            self._read(page)
        else:
            self._document(page)

    def _read(self, element: ET.Element) -> None:
        run = _run(element.text)
        for child in element:
            if not any(_is_container(inner) for inner in child.iter()):
                run.append(child)
                continue
            self._around(run)
            if _is_container(child):
                self._document(child)
            else:
                self._read(child)
            run = _run(child.tail)
        self._around(run)

    def _around(self, run: ET.Element) -> None:
        self.units.text([line for line in _lines(run) if not _FOOTER.match(line)], [])

    def _document(self, element: ET.Element) -> None:
        self.containers += 1
        if self.containers > 1:
            _later_document(element, self.units, self.containers - 1)
            return
        title = next((e for e in element.iter() if _MAIN_TITLE in _classes(e)), None)
        if title is not None:
            self.title = " ".join(_lines(title)) or None
        _walk(element, self.units)


def _later_document(container: ET.Element, units: Units, position: int) -> None:
    """One provision for a document after the first: `anx_<n>` for an annex, with its own
    number or letter, else `doc_<position>`, which no annex can have. Its first run of
    titles is its heading."""
    titles: list[ET.Element] = []
    for child in container:
        if _skipped(child):
            continue
        if {_DOC_TITLE, _MAIN_TITLE} & set(_classes(child).split()):
            titles.append(child)
        elif titles or local(child.tag) != "p":
            break  # only a paragraph (a "TRANSLATION" line) can stand before the title
    lines = [line for title in titles for line in _lines(title)]
    number = _annex_number(container.get("id") or "", lines)
    heading, text = " ".join(lines) or None, _without(container, titles)
    if number is None:
        units.add("doc", None, heading, text, [], path=f"doc_{position}")
    else:
        units.add("anx", number, heading, text, [])


def _annex_number(container_id: str, title: list[str]) -> str | None:
    """An annex's own number or letter, from its title (`ANNEX II`, `BIJLAGE B`), else from
    its container's id (`agr_1.anx_1`). None for any other document, and for an annex that
    states neither."""
    if title and (found := _ANNEX_TITLE.match(title[0])):
        part = (found["bracket"] or found["half"] or "").lower()
        return found["number"] + (part or found["hyphen"] or found["space"] or "")
    found = _ANNEX_ID.search(container_id)
    return found.group(1) if found else None


def _header_language(text: str) -> str:
    """The edition's language from the OJ header. A page whose annexes are in other
    languages names those after its own: `DE EN EN EN` heads the "Amtsblatt"."""
    return text.split()[0]


def read_xhtml(body: bytes) -> XhtmlText:
    """Read CELLAR's XHTML into its language, title and provisions."""
    if len(body) > MAX_BYTES:
        msg = f"the XHTML is {len(body):,} bytes, more than {MAX_BYTES:,}"
        raise ParseError(msg)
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
        if _HEADER_LANGUAGE & set(classes.split()) and text:
            language = _header_language(text)
            break
        if "reference" in classes.split() and text.count("—") >= 2:
            language = text.split("—")[1].strip()
            break
    units = Units()
    document = _Page(page, units)
    return XhtmlText(language, document.title, units)

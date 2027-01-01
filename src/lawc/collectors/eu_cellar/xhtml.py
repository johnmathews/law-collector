"""CELLAR's XHTML rendering: the fallback when a language has no Formex.

The OJ and consolidated texts in XHTML mark their structure with ELI subdivision ids:
`<div class="eli-subdivision" id="art_1">`, `rct_1` for a recital, `anx_II` for an
annex. Those ids are the provision paths, the same the Formex reader gives. The text
outside them (title, citations, final formula, a short notice) goes to `txt`.

An OJ page can hold several documents: the act, then each annex, protocol or agreement in
an `eli-container` of its own. The first is the act. Each later one becomes one provision:
`anx_<n>` for an annex, by its own number, and `doc_<n>` for any other, by its place on the
page, so a protocol never takes an annex's number (W47).

A language's XHTML can be several files, which CELLAR gives in one ZIP: the act in the first
file, each later document in one of its own (W50). `read_xhtml_zip` reads them as one page
that holds the same documents. The files' order comes from their names alone, which carry the
OJ page each starts on, and a ZIP that leaves the order or a file's text in doubt is refused.

Page furniture is left out: the OJ header table (`oj-hd-*`, `hd-*` on pages of before
about 2013, but not `hd-column`, the heading of a table's column), a consolidation's reference line
and disclaimer, and the amendment markers (`►B`, `►M1`, `◄`). The plain DOCTYPE is
allowed; an ENTITY is not (`_xml.read_xml`).

A page must have a mark of an EU document (`_MARK_CLASSES` and below): its title and dates come
from CELLAR's metadata, so they say nothing about the file (W80).
"""

import io
import re
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath

from lawc.collectors.base import ParseError, WebPageError
from lawc.collectors.eu_cellar._xml import local, read_xml
from lawc.collectors.eu_cellar.formex import BoundedZip
from lawc.collectors.eu_cellar.text import Units, collapse

MAX_BYTES = 40 * 1024 * 1024
"""Above the largest page accepted (35 MB): a page of few elements and much text passes the
element bound, and its text costs many times its size to read (eu-cellar.md §5). The HTML
of an XHTML ZIP has the same bound, all its files together."""
_FILE_NAME = re.compile(r"(?P<issue>[^./]+)\.(?P<place>\d{8})\.doc\.html")
"""A file of an XHTML ZIP, `L_2010283NL.01001201.doc.html`: the OJ issue and language, then
the volume (01), the page the document starts on (0012) and its place on that page (01)."""
_IMAGES = frozenset({".gif", ".jpeg", ".jpg", ".png", ".tif", ".tiff"})
_UNIT_ID = re.compile(r"^(art|rct|anx)_([^.]+)$")
_MARKERS = re.compile(r"[►▼◄](?:[A-Z]+\d*)?")
_SKIP_TAGS = frozenset({"head", "script", "style", "img", "hr", "col", "colgroup"})
_SKIP_CLASSES = ("oj-hd-", "hd-", "reference", "disclaimer", "arrow", "separator", "modref")
_COLUMN = "hd-column"
"""The heading of a table's column: text, unlike the other `hd-` classes, the page header's."""
_INLINE = frozenset(
    {"span", "a", "em", "strong", "i", "b", "u", "sup", "sub", "abbr", "q", "code", "br"}
)
_BLOCK_HEAD = ("eli-title", "sti-art", "stitle-article")
_TITLE_ART = ("ti-art", "title-article")
_CONTAINER = "eli-container"
_MAIN_TITLE = "eli-main-title"
_DOC_TITLE = "oj-doc-ti"
_OLD_DOC_TITLE = "doc-ti"  # on pages of before about 2013, which mark no containers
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
_REFERENCE = frozenset({"reference"})  # `02099R0001 — EN — 01.01.2100 — 001.001 — 1`

# The marks of an EU document. Each of the 5,329 pages stored on 2026-12-31 has at least one.
_MARK_CLASSES = _HEADER_LANGUAGE | {_CONTAINER}
_MARK_COMMENT = re.compile(rb"<!--\s*CONVEX\s*#\s*converter_version:")
"""The Publications Office's converter names itself; the only mark of the Commission's own
documents, whose classes are those of a text editor (`Normal`, `Heading1`)."""
_MARK_TITLE = re.compile(r"\b\d{5}[A-Z]{1,2}\d{4}(?:\(\d\d\))? — [A-Z]{2} — \d\d\.\d\d\.\d{4}$")
"""The reference line as the page's title, on old consolidations that have no class at all:
`Consolidated TEXT: 32004D0003(02) — EN — 03.11.2004`. A number alone is no mark: a web page
can name the act it was asked for."""
_MAX_TITLE = 80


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
    return any(c.startswith(_SKIP_CLASSES) and c != _COLUMN for c in classes)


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
    container inside another is part of it; a page without one is one document. `read` takes
    the files of an XHTML ZIP one after the other, as if they were one page."""

    def __init__(self, units: Units, containers: int = 0) -> None:
        self.units = units
        self.containers = containers
        self.title: str | None = None

    def read(self, page: ET.Element) -> None:
        if any(_is_container(element) for element in page.iter()):
            self._read(page)
        else:
            self._document(page, whole_page=True)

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

    def _document(self, element: ET.Element, *, whole_page: bool = False) -> None:
        self.containers += 1
        if self.containers > 1:
            _later_document(element, self.units, self.containers - 1, whole_page=whole_page)
            return
        title = next((e for e in element.iter() if _MAIN_TITLE in _classes(e)), None)
        if title is not None:
            self.title = " ".join(_lines(title)) or None
        _walk(element, self.units)


def _later_document(
    container: ET.Element, units: Units, position: int, *, whole_page: bool
) -> None:
    """One provision for a document after the first: `anx_<n>` for an annex, with its own
    number or letter, else `doc_<position>`, which no annex can have. Its first run of
    titles is its heading. A `whole_page` (a file of a ZIP) starts with the OJ header, a
    table without text, and can have the older class of title."""
    title_classes = {_DOC_TITLE, _MAIN_TITLE} | ({_OLD_DOC_TITLE} if whole_page else set())
    titles: list[ET.Element] = []
    for child in container:
        if _skipped(child) or (whole_page and not titles and not _lines(child)):
            continue
        if title_classes & set(_classes(child).split()):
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
    page = _body(root)
    if not _is_marked(root, body):
        title = _page_title(root)
        named = f"title {title[:_MAX_TITLE]!r}" if title else "no title"
        msg = f"the page has no mark of an EU document ({named})"
        raise WebPageError(msg)
    units = Units()
    document = _Page(units)
    document.read(page)
    return XhtmlText(_language(page), document.title, units)


def _body(root: ET.Element) -> ET.Element:
    if local(root.tag) != "html":
        msg = f"not XHTML (root element {root.tag!r})"
        raise ParseError(msg)
    page = root.find(f"{root.tag[: -len('html')]}body")
    if page is None:
        msg = "the XHTML has no body"
        raise ParseError(msg)
    return page


def _page_title(root: ET.Element) -> str:
    title = next((e for e in root.iter() if local(e.tag) == "title"), None)
    return "" if title is None else collapse("".join(title.itertext()))


def _outermost(
    root: ET.Element, *kinds: frozenset[str], tag: str | None = None
) -> Iterator[tuple[frozenset[str], ET.Element]]:
    """The elements with a class of a kind, in document order, each with that kind. One inside
    another of its kind is left out: the outer text holds its text, so what the outer one does
    not state, it does not state either. So each text is read once for a kind, however deep the
    elements stand in one another."""
    waiting = [(root, kinds)]
    while waiting:
        element, wanted = waiting.pop()
        if tag is None or element.tag == tag:
            classes = _classes(element).split()
            found = [kind for kind in wanted if not kind.isdisjoint(classes)]
            yield from ((kind, element) for kind in found)
            wanted = tuple(kind for kind in wanted if kind not in found)
        if wanted:
            waiting += [(child, wanted) for child in reversed(element)]


def _is_reference_line(text: str) -> bool:
    return text.count("—") >= 2


def _is_marked(root: ET.Element, body: bytes) -> bool:
    """Whether a page has a mark that the EU's own pages have and a web page has not."""
    for kind, element in _outermost(root, _MARK_CLASSES, _REFERENCE):
        if kind is _MARK_CLASSES or _is_reference_line("".join(element.itertext())):
            return True
    return bool(_MARK_COMMENT.search(body) or _MARK_TITLE.search(_page_title(root)))


def _language(page: ET.Element) -> str | None:
    """The language the page's header or reference line states, if it has one."""
    paragraph = f"{page.tag[: -len('body')]}p"
    for kind, element in _outermost(page, _HEADER_LANGUAGE, _REFERENCE, tag=paragraph):
        text = collapse("".join(element.itertext()))
        if kind is _HEADER_LANGUAGE and text:
            return _header_language(text)
        if kind is _REFERENCE and _is_reference_line(text):
            return text.split("—")[1].strip()
    return None


class XhtmlZip(BoundedZip):
    """An XHTML ZIP: its HTML members are read, within the bounds of a Formex ZIP and, all
    together, the bound of one page."""

    what = "XHTML"
    suffix = ".html"
    content = "HTML"
    allow_doctype = True

    def __init__(self, body: bytes) -> None:
        super().__init__(body)
        if self.size > MAX_BYTES:
            msg = (
                f"the XHTML ZIP unpacks to {self.size:,} bytes of HTML in all, "
                f"more than {MAX_BYTES:,}"
            )
            raise ParseError(msg)


def is_xhtml_zip(body: bytes) -> bool:
    """Whether a ZIP holds HTML files and no XML (a Formex ZIP always holds XML). Reads only
    the ZIP's directory."""
    try:
        names = [name.lower() for name in zipfile.ZipFile(io.BytesIO(body)).namelist()]
    except (zipfile.BadZipFile, ValueError):
        return False
    return any(name.endswith(XhtmlZip.suffix) for name in names) and not any(
        name.endswith(".xml") for name in names
    )


def _files_in_order(names: Sequence[str]) -> list[str]:
    """The HTML files in the order of the OJ, or ParseError when the names do not give one
    or a member is of a kind that could hold text this reader does not see."""
    places: dict[str, str] = {}
    issues: set[str] = set()
    for name in names:
        kind = PurePosixPath(name).suffix.lower()
        if kind in _IMAGES:
            continue
        if kind != XhtmlZip.suffix:
            what = f"a {kind} file" if kind else "a file without a type"
            msg = f"the XHTML ZIP holds {what}, neither HTML nor an image: {name}"
            raise ParseError(msg)
        found = _FILE_NAME.fullmatch(name)
        if found is None:
            msg = f"the XHTML ZIP does not give the order of its files in their names: {name}"
            raise ParseError(msg)
        if name in places:
            msg = f"the XHTML ZIP holds two files named {name}"
            raise ParseError(msg)
        places[name] = found["place"]
        issues.add(found["issue"])
    if len(issues) != 1:
        msg = f"the XHTML ZIP holds files of {len(issues)} issues: {', '.join(sorted(issues))}"
        raise ParseError(msg)
    return sorted(places, key=places.__getitem__)


def read_xhtml_zip(body: bytes) -> XhtmlText:
    """Read an XHTML ZIP into its language, title and provisions, one file at a time."""
    archive = XhtmlZip(body)
    units = Units()
    document = _Page(units)
    languages: set[str] = set()
    for name in _files_in_order(archive.names()):
        page = _body(archive.xml(name))
        # Read by itself first: a file that adds nothing (only an image) would leave no trace.
        alone = _Page(Units(), document.containers)
        alone.read(page)
        if not alone.units.provisions():
            msg = f"the XHTML ZIP holds no text in its file {name}"
            raise ParseError(msg)
        document.read(page)
        if (language := _language(page)) is not None:
            languages.add(language)
    if len(languages) > 1:
        msg = f"the XHTML ZIP's files are in several languages: {', '.join(sorted(languages))}"
        raise ParseError(msg)
    return XhtmlText(next(iter(languages), None), document.title, units)

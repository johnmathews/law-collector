"""The publication parser: one officiële-publicatie XML file plus its metadata. Pure.

A publication file is `<officiele-publicatie>` around a masthead `kop` and one body
element named after the collection (`staatsblad`, `staatscourant`, `kamerstuk`,
`handelingen`, `kamervragen`, `tractatenblad`). The XSD it declares is one of those in
`source.toml` (`op-consolidated`, `OP`, the oproepingen, the 2012 `op-xsd` and SDU's
`op-xsd-transitie`). One older shape declares a DTD instead: exactly one DOCTYPE
(`DTD_DOCTYPE`), named `op-dtd/offpublicatie-1.0`, is accepted in the prolog and removed
before the hardened reader sees the file; any other DOCTYPE or ENTITY is still refused.
An `officiele-publicatie` file that declares nothing is named by its kind: a court's
insolvency list, recognised by its metadata, is `op-undeclared/stcrt-insolventies`; a file
that is partly one (an insolvency rubriek or configuration, but not the whole rule) is
`<none>`, drift; any other Staatscourant file is `op-undeclared/officiele-publicatie`
(W43), and one of another collection is `<none>`. A Staatscourant
publication delivered through the LVBB is in STOP instead; `stop.py` names its two layers
and turns its text into the same vocabulary. A pre-2009 file in SDU's markup (`<stcart>`,
`<staatsbl>`) of the one DTD version seen is named `op-sdu/<root>/<dtd version>`, and
`sdu.py` turns it into the same vocabulary. An editing-tool export (`<tan:document>`) is
named `op-refused/tangelo-document`, which `source.toml` lists as refused, and `parse`
refuses it. Any other file without a schema is
`<none>`, which the run counts as drift, and `parse` refuses it.

A file's own `<metadata>` holds only a pointer to the metadata record, which `fetch`
downloads and passes in `DocRef.hints["metadata"]` as `[name, scheme, content]` entries
(docs/sources/nl-op.md §3).

One publication is one work with one expression. Provisions (§5 of the doc):

- each outermost `artikel`, `divisie`, `vraag`, `antwoord` and `spreekbeurt` is a unit
  provision, `<tag>-<number>` or `<tag>@<position>`;
- the text around the units becomes numbered blocks `tekst-1`, `tekst-2`, ... in order,
  so a publication without units (a motion, a notice) is one provision, `tekst-1`.

`authoritative` is true for the three gazettes published on or after 1 July 2009, since
when their electronic edition has been the authentic, legally binding one
(`ELECTRONIC_AUTHENTIC_FROM`, by the publication date), false for a gazette published
before it (the owner's decision, 2026-12-24), and false for the parliamentary papers, which
promulgate nothing (`AUTHORITATIVE_COLLECTIONS`, docs/sources/nl-op.md §5).
"""

import re
from collections.abc import Collection as Names
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from pydantic import JsonValue

from lawc.collectors.base import (
    Alias,
    NormalizedDocument,
    NormalizedExpression,
    NormalizedProvision,
    NormalizedWork,
    ParseError,
    RawSnapshot,
)
from lawc.collectors.nl_bwb._xml import plain_text, read_xml
from lawc.collectors.nl_op import marks, sdu, stop, tables
from lawc.collectors.nl_op.collections import IN_SCOPE
from lawc.marked_text import MARKED_CHANGES

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element

SOURCE_FORMAT = "op-xml"
STOP_FORMAT = "stop-xml"
LANGUAGE = "nl"
JURISDICTION = "NL"
ROOT = "officiele-publicatie"
METADATA_ROOT = "metadata_gegevens"
AUTHENTIC_URL = "https://zoek.officielebekendmakingen.nl/{}.html"  # a link; never requested
XSI_LOCATION = "{http://www.w3.org/2001/XMLSchema-instance}noNamespaceSchemaLocation"
_SCHEMA_BYTES = re.compile(rb"""noNamespaceSchemaLocation\s*=\s*(?:"([^"]+)"|'([^']+)')""")
_SNIFF_BYTES = 4096
AUTHORITATIVE_COLLECTIONS = frozenset({"stb", "stcrt", "trb"})
"""The Staatsblad, Staatscourant and Tractatenblad: promulgation gazettes, authentic in
their electronic edition since 1 July 2009 (Bekendmakingswet as amended by the Wet
elektronische bekendmaking). Kamerstukken, Handelingen and Kamervragen are not."""
ELECTRONIC_AUTHENTIC_FROM = date(2009, 7, 1)
"""The first publication date whose electronic gazette edition is the authentic one. A
gazette publication before it is not authoritative: its paper edition was."""

# Units: each outermost one is a provision of its own.
UNITS = frozenset({"artikel", "divisie", "vraag", "antwoord", "spreekbeurt"})
# Inside a line: these continue it. Every other element starts and ends a line.
_INLINE = frozenset(
    {
        "nadruk",
        "extref",
        "intref",
        "sup",
        "sub",
        "inf",  # subscript in the OP vocabulary: CO<inf>2</inf> (W40)
        "naam",
        "voornaam",
        "achternaam",
        "tussenvoegsel",
        "voorvoegsels",
        "titulatuur",
        "politiek",
        "datum",
        "organisatie",
        "kamervraagonderwerp",
        "afkorting",
        "term",
        "redactie",
        "nootref",
        "dossiernr",
        "raadnr",
        "ondernummer",
    }
)
_NUMBERS = frozenset({"li.nr", "lidnr", "nr"})  # prefix the next line
_SKIP = frozenset({"metadata", "colspec"})
_NOTE = "noot"


# --- metadata ------------------------------------------------------------------------ #


def parse_metadata(body: bytes) -> list[list[str]]:
    """A publication's metadata record as `[name, scheme, content]` entries, in order."""
    root = read_xml(body, "metadata record")
    if root.tag != METADATA_ROOT:
        msg = f"not a metadata record: the root element is <{root.tag}>, not <{METADATA_ROOT}>"
        raise ParseError(msg)
    entries: list[list[str]] = []
    for element in root.iter("metadata"):
        name, content = element.get("name"), element.get("content")
        if not name or content is None:
            msg = f"metadata record: an entry without a name or content ({name!r})"
            raise ParseError(msg)
        entries.append([name, element.get("scheme", ""), content])
    return entries


class _Record:
    """Lookups in a metadata record."""

    def __init__(self, entries: list[tuple[str, str, str]]) -> None:
        self.entries = entries

    @classmethod
    def from_hints(cls, value: JsonValue) -> "_Record":
        """The record `fetch` put in `hints["metadata"]`; ParseError when it is missing or
        is not a list of `[name, scheme, content]` strings."""
        entries: list[tuple[str, str, str]] = []
        for entry in value if isinstance(value, list) else []:
            items = entry if isinstance(entry, list) else []
            parts = [part for part in items if isinstance(part, str)]
            if len(items) != 3 or len(parts) != 3:
                entries = []
                break
            entries.append((parts[0], parts[1], parts[2]))
        if not entries:
            msg = (
                "the reference carries no metadata record (hints['metadata']); fetch adds it "
                "from the publication's metadata manifestation"
            )
            raise ParseError(msg)
        return cls(entries)

    def first(self, name: str) -> str | None:
        for entry_name, _, content in self.entries:
            if entry_name == name and content.strip():
                return content.strip()
        return None

    def by_scheme(self, name: str) -> dict[str, str]:
        return {scheme: content for n, scheme, content in self.entries if n == name}


def _date(value: str, what: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        msg = f"metadata: unreadable {what} {value!r}"
        raise ParseError(msg) from error


# --- schema versions ---------------------------------------------------------------- #


_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
_DATED_FILE = re.compile(r"(?P<stem>[\w-]+?)_(?P<date>\d{4}-\d{2}-\d{2})_(?P<variant>[\w-]+)\.xsd")
_NUMBERED = re.compile(r"(?P<name>[a-z][\w-]*?)-(?P<version>\d{4}-\d+)")


def schema_from_location(location: str) -> str:
    """The `<directory>/<version>` a schema location names; the whole location when it has
    another shape, so drift still shows. Three shapes are known:

    - an XSD in the repository: `.../OP/2020-10-12/xsd/OP.xsd` gives `OP/2020-10-12`;
    - a bare file name with a date, which is how the same repository files are named:
      `oproepingen_schema_2014-04-22_hoofdstroom.xsd` gives
      `oproepingen_schema_hoofdstroom/2014-04-22`, the name the URL of that file gives;
    - a 2012 schema URL without a file: `.../schema/op-xsd-2012-3` gives `op-xsd/2012-3`;
    - an SDU "extern" URL with a dated directory and the file of that date:
      `.../op-xsd-transitie/extern/2014-05-15/op-xsd-2014-05-15.xsd` gives
      `op-xsd-transitie/2014-05-15`; another file name there keeps the whole location.
    """
    value = location.strip()
    parts = urlsplit(value).path.split("/")
    if len(parts) >= 4 and parts[-2] == "xsd" and parts[-4] and parts[-3]:
        return f"{parts[-4]}/{parts[-3]}"
    if (
        "://" in value
        and len(parts) >= 4
        and parts[-3] == "extern"
        and parts[-4]
        and _DATE.fullmatch(parts[-2])
        and parts[-1] == f"op-xsd-{parts[-2]}.xsd"
    ):
        return f"{parts[-4]}/{parts[-2]}"
    if dated := _DATED_FILE.fullmatch(value):
        return f"{dated['stem']}_{dated['variant']}/{dated['date']}"
    if "://" in value and (numbered := _NUMBERED.fullmatch(parts[-1])):
        return f"{numbered['name']}/{numbered['version']}"
    return value


DTD_SCHEMA = "op-dtd/offpublicatie-1.0"
"""The name of a file that declares the officiele-publicaties DTD (`DTD_DOCTYPE`): its
system file `offpublicatie.dtd` and the version in its public id."""
DTD_DOCTYPE = (
    b'<!DOCTYPE officiele-publicatie PUBLIC "-//Overheid//Officiele publicaties 1.0//NL" '
    b'"http://standaarden.overheid.nl/op/dtd/offpublicatie.dtd"'
)
"""The one document type declaration nl_op accepts, byte for byte: that public id and that
system id, closed by `>` or by an empty internal subset `[]>` (a 2011 kamervraag, W40)."""
_DTD_PROLOG = re.compile(
    rb"\A(?:\xef\xbb\xbf)?(?:<\?xml [^<>?]*\?>)?[ \t\r\n]*"
    rb"(?P<doctype>" + re.escape(DTD_DOCTYPE) + rb"(?:\[\])?>)"
)


def without_dtd(body: bytes) -> tuple[bytes, bool]:
    """`body` without the accepted DOCTYPE, and whether it had it.

    Only `DTD_DOCTYPE` is removed, and only where a prolog may hold it: after an optional
    BOM, XML declaration and whitespace, before anything else. It must close at once or
    with an empty internal subset, so it declares no entity. The DTD is never read or
    requested. Everything else goes on to `read_xml` unchanged, which still refuses any
    other DOCTYPE and any ENTITY anywhere in a file in an ASCII-compatible encoding, so a
    second declaration, an internal subset, an XXE or a billion-laughs payload are refused
    as before. (Its byte search misses a UTF-16 body: a gap of the shared reader, with a
    follow-up of its own.)
    """
    match = _DTD_PROLOG.match(body)
    if match is None:
        return body, False
    return body[: match.start("doctype")] + body[match.end("doctype") :], True


def declared_schema(body: bytes) -> str | None:
    """The schema a publication file declares: its XSD, read from the first bytes,
    `DTD_SCHEMA` for the accepted DOCTYPE, or a STOP delivery's name
    (`stop.declared_version`); None when it declares none."""
    match = _SCHEMA_BYTES.search(body[:_SNIFF_BYTES])
    if match is not None:
        location = match.group(1) or match.group(2)
        return schema_from_location(location.decode("utf-8", errors="replace"))
    if without_dtd(body)[1]:
        return DTD_SCHEMA
    return stop.declared_version(body, _SNIFF_BYTES)


UNDECLARED = "<none>"
"""The name of a file that declares no schema and that no rule below names. It is never
in `source.toml`, so the run counts it as drift (and `parse` refuses the file)."""
INSOLVENCY_LIST = "op-undeclared/stcrt-insolventies"
"""The name of a court's insolvency list, which declares no XSD (run 3: all 21 of them)."""
INSOLVENCY_RUBRIEK = "faillissement, surseance van betaling of schuldsanering"
INSOLVENCY_CONFIGURATION = "MC-OEP-StcrtOprofJurKenFail-Web"
UNDECLARED_PUBLICATION = "op-undeclared/officiele-publicatie"
"""The name of any other Staatscourant `officiele-publicatie` file that declares nothing and
is not partly an insolvency list (run 22: `stcrt-2025-33221`, a 2025 notice in the
op-consolidated vocabulary). It parses with the same reader. Other collections stay
`UNDECLARED`."""
UNDECLARED_COLLECTION = "stcrt"
TANGELO_NS = "http://www.tangelo.nl"
TANGELO_ROOT = f"{{{TANGELO_NS}}}document"
TANGELO_SCHEMA = "op-refused/tangelo-document"
"""The name of a ministry's editing-tool export (root `document` in the Tangelo namespace,
HTML-like content; run 25: `kst-36625-1`). `source.toml` lists it under
`refused_schema_versions`: `parse` refuses it, so it counts as a parse failure, not drift."""
TANGELO_REFUSED = "an editing-tool export, not the publication markup: not read"


_DECLARATION = re.compile(rb"<!(DOCTYPE|ENTITY)", re.IGNORECASE)
"""A DOCTYPE other than the accepted one, or an ENTITY: `read_xml` refuses the file, and a
file with one does not declare "nothing", so no rule for undeclared files names it."""
_BOM = b"\xef\xbb\xbf"
_NAME = rb"[A-Za-z_][\w.\-]*(?::[A-Za-z_][\w.\-]*)?"
_START = re.compile(rb"<(" + _NAME + rb")")
_ATTRIBUTE = re.compile(rb"\s+(" + _NAME + rb")\s*=\s*(?:\"([^\"<]*)\"|'([^'<]*)')")
_TAG_END = re.compile(rb"\s*/?>")
_SPACE = re.compile(rb"[ \t\r\n]*")


def _rubrieken(record: _Record) -> list[str]:
    return [
        content
        for name, scheme, content in record.entries
        if name == "DC.type" and scheme == "OVERHEIDop.Rubriek"
    ]


def _has_insolvency_configuration(record: _Record) -> bool:
    return any(
        f"/MasterConfiguraties/{INSOLVENCY_CONFIGURATION}/" in content
        for name, _, content in record.entries
        if name == "OVERHEIDop.configuratie"
    )


def _is_insolvency_list(collection: str, record: _Record) -> bool:
    """A Staatscourant publication whose rubriek and master configuration are the
    insolvency lists' (the three together identify exactly the 21 of run 3). Every
    rubriek entry must be the insolvency one, and there must be one: a list that also
    carries another rubriek is a new shape, and is read before it is accepted."""
    rubrieken = _rubrieken(record)
    return (
        collection == "stcrt"
        and bool(rubrieken)
        and all(rubriek == INSOLVENCY_RUBRIEK for rubriek in rubrieken)
        and _has_insolvency_configuration(record)
    )


def _is_partly_insolvency_list(record: _Record) -> bool:
    """The record carries the insolvency rubriek or configuration, but the whole rule
    (`_is_insolvency_list`) does not hold: a list the repository changed or broke. It stays
    `<none>`, drift, rather than `UNDECLARED_PUBLICATION`."""
    return INSOLVENCY_RUBRIEK in _rubrieken(record) or _has_insolvency_configuration(record)


_SCHEMA_LOCATION = "chemaLocation"
"""What ends the local name of any schema-location attribute (`schemaLocation`,
`noNamespaceSchemaLocation`), whatever its prefix: a root that carries one declares a
schema, so no rule for undeclared files applies to it."""


@dataclass(frozen=True)
class _RootStartTag:
    """The root's start tag as read from the first bytes, without parsing."""

    tag: str | None
    """The root's name as `read_xml` gives it (`{namespace}local` or `local`), or None when
    the start tag does not close within the window or its namespace is not plain to see.
    So the sniff names a root only when the parser will see the same one."""
    declares_location: bool
    """An attribute whose local name ends in `_SCHEMA_LOCATION`, in any spelling."""
    end: int
    """Where the start tag ends in the body."""


def _attributes(window: bytes, pos: int) -> tuple[dict[bytes, bytes], int, bool] | None:
    """The attributes of a start tag from `pos` (just after its name), where they end, and
    whether the tag closes there; None for a repeated attribute (not well-formed)."""
    attributes: dict[bytes, bytes] = {}
    while (attribute := _ATTRIBUTE.match(window, pos)) is not None:
        name = attribute.group(1)
        if name in attributes:
            return None
        value = attribute.group(2)
        attributes[name] = attribute.group(3) if value is None else value
        pos = attribute.end()
    tag_end = _TAG_END.match(window, pos)
    return attributes, pos if tag_end is None else tag_end.end(), tag_end is not None


def _root_start_tag(body: bytes) -> _RootStartTag | None:
    """The first element's start tag, read strictly from the first `_SNIFF_BYTES`: after an
    optional BOM, only whitespace, processing instructions (the XML declaration among them)
    and comments may come before it. Anything else first (a DOCTYPE, CDATA, text) gives
    None, so a root inside a comment, a CDATA section or a processing instruction is never
    taken for the real one."""
    window = body[:_SNIFF_BYTES]
    pos = len(_BOM) if window.startswith(_BOM) else 0
    while True:
        pos = _SPACE.match(window, pos).end()  # type: ignore[union-attr]
        if window.startswith(b"<?", pos):
            end = window.find(b"?>", pos + 2)
            if end < 0:
                return None
            pos = end + 2
        elif window.startswith(b"<!--", pos):
            end = window.find(b"-->", pos + 4)
            if end < 0 or b"--" in window[pos + 4 : end]:
                return None
            pos = end + 3
        else:
            break
    start = _START.match(window, pos)
    if start is None:
        return None
    read = _attributes(window, start.end())
    if read is None:
        return None
    attributes, pos, closed = read
    declares_location = any(
        name.rpartition(b":")[2].endswith(_SCHEMA_LOCATION.encode())
        for name in attributes
        if name != b"xmlns" and not name.startswith(b"xmlns:")
    )
    tag = _qualified(start.group(1), attributes) if closed else None
    return _RootStartTag(tag, declares_location, pos)


_SDU_VERSION = re.compile(rb"<versie(?=[\s/>])")
_HIDING = re.compile(rb"<!--|<\?|<!\[CDATA\[|xmlns")


def _sdu_version(body: bytes) -> str | None:
    """The `dtd` of an SDU file's first `<versie>` (in `frontm`), read from the first
    `_SNIFF_BYTES` after the root's start tag; None when there is none there, or when a
    comment, a processing instruction, a CDATA section or a namespace declaration comes
    before it, so the element read is the one the parser finds first."""
    start = _root_start_tag(body)
    if start is None or start.tag is None:
        return None
    window = body[:_SNIFF_BYTES]
    versie = _SDU_VERSION.search(window, start.end)
    if versie is None or _HIDING.search(window, start.end, versie.start()) is not None:
        return None
    read = _attributes(window, versie.end())
    if read is None or not read[2]:
        return None
    dtd = read[0].get(b"dtd")
    if dtd is None or not dtd.isascii() or b"&" in dtd:
        return None
    return dtd.decode("ascii")


def _sdu_version_agrees(body: bytes, root: "Element") -> bool:
    """Whether the sniff's `versie` is the version `sdu.VERSIONS` names, and is the first
    `versie` the parser finds, with the same `dtd`."""
    expected = sdu.VERSIONS[root.tag]
    first = next(root.iter("versie"), None)
    return _sdu_version(body) == expected and first is not None and first.get("dtd") == expected


def _qualified(name: bytes, attributes: dict[bytes, bytes]) -> str | None:
    """The root's name as the parser spells it, from the namespace its own start tag binds
    (a root has no ancestor to inherit one from); None for an unbound prefix, or a namespace
    with a reference or a non-ASCII byte in it."""
    prefix, _, local = name.rpartition(b":")
    namespace = attributes.get(b"xmlns:" + prefix if prefix else b"xmlns", b"")
    if prefix and not namespace:
        return None
    if not namespace:
        return local.decode("ascii")
    if b"&" in namespace or not namespace.isascii():
        return None
    return f"{{{namespace.decode('ascii')}}}{local.decode('ascii')}"


def _declares_a_location(root: "Element") -> bool:
    """The parsed root's side of `_RootStartTag.declares_location`: any attribute whose
    local name ends in `_SCHEMA_LOCATION`."""
    return any(name.rpartition("}")[2].endswith(_SCHEMA_LOCATION) for name in root.attrib)


def _sniffed_as_parsed(body: bytes, root: "Element") -> bool:
    """Whether the sniff read the parsed root: its start tag closes within the first bytes,
    names the same element and carries no schema location in any form."""
    start = _root_start_tag(body)
    return (
        start is not None
        and start.tag == root.tag
        and not start.declares_location
        and not _declares_a_location(root)
    )


def schema_version(raw: RawSnapshot) -> str:
    """What the run tallies for a file (`declared_schema_version`): what it declares. For a
    file that declares nothing, its kind: `op-sdu/<root>/<dtd version>` for the pre-2009 SDU markup,
    `TANGELO_SCHEMA` for an editing-tool export, and for an `officiele-publicatie`
    `INSOLVENCY_LIST` when its reference shows a court's insolvency list, `UNDECLARED` when
    it shows part of one, else `UNDECLARED_PUBLICATION` for a Staatscourant file whose
    root start tag closes within the first bytes and carries no schema location in any
    form, and `UNDECLARED` for any other. Any other file, and any file with
    a DOCTYPE other than the accepted one or an ENTITY, is `UNDECLARED`. Never None, so no
    file escapes the drift count."""
    declared = declared_schema(raw.body)
    if declared is not None:
        return declared
    if _DECLARATION.search(raw.body):  # another DOCTYPE or an ENTITY: not "nothing"
        return UNDECLARED
    start = _root_start_tag(raw.body)
    if start is None or start.tag is None:  # not XML, or a root the parser may see otherwise
        return UNDECLARED
    code = raw.ref.hints.get("collection")
    if (sdu_schema := sdu.SCHEMAS.get(start.tag)) is not None:
        if (
            start.declares_location
            or code != sdu.COLLECTIONS[start.tag]
            or _sdu_version(raw.body) != sdu.VERSIONS[start.tag]
        ):
            return UNDECLARED
        return sdu_schema
    if start.tag == TANGELO_ROOT:
        return TANGELO_SCHEMA
    if start.tag != ROOT:  # other XML, a moved root
        return UNDECLARED
    try:
        record = _Record.from_hints(raw.ref.hints.get("metadata"))
    except ParseError:
        return UNDECLARED
    if start.declares_location:  # a schema location the rules for undeclared files missed
        return UNDECLARED
    if isinstance(code, str) and _is_insolvency_list(code, record):
        return INSOLVENCY_LIST
    if _is_partly_insolvency_list(record) or code != UNDECLARED_COLLECTION:
        return UNDECLARED
    return UNDECLARED_PUBLICATION


# --- text ------------------------------------------------------------------------------ #


class _Lines:
    """A provision's text as lines (one per paragraph, item, row, heading), plus its notes."""

    def __init__(self) -> None:
        self.lines: list[str] = []
        self.notes: list[str] = []
        self._buffer: list[str] = []
        self._prefix = ""

    def text(self, value: str | None) -> None:
        if value:
            self._buffer.append(value)

    def number(self, value: str) -> None:
        self.flush()
        number = " ".join(value.split())
        if number:
            self._prefix = f"{self._prefix} {number}" if self._prefix else number

    def line(self, value: str) -> None:
        self.flush()
        self._buffer.append(value)
        self.flush()

    def note(self, element: "Element") -> None:
        nr = element.find("noot.nr")
        number = plain_text(nr) if nr is not None else ""
        text = plain_text(element, exclude=frozenset({"noot.nr"}))
        if text:
            self.notes.append(f"noot {number}: {text}" if number else f"noot: {text}")

    def flush(self) -> None:
        line = " ".join("".join(self._buffer).split())
        self._buffer.clear()
        if line:
            if self._prefix:
                line, self._prefix = f"{self._prefix} {line}", ""
            self.lines.append(line)

    def result(self) -> str:
        self.flush()
        return "\n".join(self.lines + self.notes)


def _cell(cell: "Element") -> str:
    if cell.tag == "entrytbl":  # a table inside the cell
        return " ".join(plain_text(entry) for entry in cell.iter("entry"))
    return plain_text(cell)


def _row(row: "Element") -> str:
    return tables.row_text(row, _cell)


def _render(element: "Element", out: _Lines, *, skip: frozenset[str] = frozenset()) -> None:
    """Render `element`'s content into `out`; direct children tagged `skip` are left out."""
    out.text(element.text)
    for child in element:
        tag = child.tag
        if tag in _SKIP or tag in skip or not isinstance(tag, str):
            pass
        elif tag == _NOTE:
            out.note(child)
        elif tag in _NUMBERS:
            out.number(plain_text(child))
        elif tag == "row":
            row = _row(child)
            if row:
                out.line(row)
        elif tag in _INLINE:
            _render(child, out)
        else:
            out.flush()
            _render(child, out)
            out.flush()
        out.text(child.tail)


# --- provisions ---------------------------------------------------------------------- #


def _has_unit(element: "Element") -> bool:
    return any(node.tag in UNITS for node in element.iter() if node is not element)


def _key(number: str) -> str:
    """The path key of a unit number: its last word, without trailing punctuation
    (`Vraag 3` gives `3`, `A.` gives `A`)."""
    words = number.split()
    return words[-1].rstrip(".:") if words else ""


class _Builder:
    """Collects the provisions of one body, in document order. `marked`: its text has the
    tags of `marks`, for removed and new words."""

    def __init__(self, *, marked: bool = False) -> None:
        self._marked = marked
        self.provisions: list[NormalizedProvision] = []
        self._free = _Lines()
        self._blocks = 0
        self._paths: set[str] = set()
        self._positions: dict[str, int] = {}

    def walk(self, element: "Element") -> None:
        """Free text goes into the current block; units and containers of units are split."""
        self._free.text(element.text)
        for child in element:
            tag = child.tag
            if not isinstance(tag, str) or tag in _SKIP:
                pass
            elif tag in UNITS:
                self._close_block()
                self._unit(child)
            elif _has_unit(child):
                self._free.flush()
                self.walk(child)
                self._free.flush()
            elif tag == _NOTE:
                self._free.note(child)
            elif tag in _NUMBERS:
                self._free.number(plain_text(child))
            elif tag == "row":
                row = _row(child)
                if row:
                    self._free.line(row)
            elif tag in _INLINE:
                _render(child, self._free)
            else:
                self._free.flush()
                _render(child, self._free)
                self._free.flush()
            self._free.text(child.tail)

    def finish(self) -> list[NormalizedProvision]:
        self._close_block()
        return self.provisions

    def _close_block(self) -> None:
        text = self._free.result()
        self._free = _Lines()
        if text:
            self._blocks += 1
            self._add(f"tekst-{self._blocks}", None, None, text)

    def _unit(self, element: "Element") -> None:
        tag = element.tag
        self._positions[tag] = self._positions.get(tag, 0) + 1
        kop = element.find("kop")
        nr = kop.find("nr") if kop is not None else element.find("nr")
        number = " ".join(plain_text(nr).split()) if nr is not None else ""
        titel = kop.find("titel") if kop is not None else None
        heading = plain_text(titel) if titel is not None else ""
        label = kop.find("label") if kop is not None else None
        if not number and label is not None:
            heading = " ".join(part for part in (plain_text(label), heading) if part)
        lines = _Lines()
        _render(element, lines, skip=frozenset({"kop"}) if kop is not None else frozenset({"nr"}))
        text = lines.result()
        if not text:
            text, heading = heading, ""
        if not text:
            return
        key = _key(marks.current(number) if self._marked else number)
        path = f"{tag}-{re.sub(r'\s+', '-', key)}" if key else ""
        if not path or path in self._paths:
            path = f"{tag}@{self._positions[tag]}"
        # A marked number keeps both its old and its new words; a removed unit has no number
        # that holds now, so its path is its position and the number stays free.
        shown = number.rstrip(".:") if self._marked else key
        self._add(path, shown or None, heading or None, text)

    def _add(self, path: str, number: str | None, heading: str | None, text: str) -> None:
        self._paths.add(path)
        if self._marked:
            number, heading = (value and marks.written(value) for value in (number, heading))
            text = marks.written(text)
        self.provisions.append(
            NormalizedProvision(path=path, number=number, heading=heading, text=text)
        )


def _body(root: "Element") -> "Element":
    for child in root:
        if isinstance(child.tag, str) and child.tag not in ("metadata", "kop"):
            return child
    msg = "the publication has no body: only metadata and a masthead under <officiele-publicatie>"
    raise ParseError(msg)


def _optional(fields: Iterator[tuple[str, str | None]]) -> dict[str, JsonValue]:
    return {key: value for key, value in fields if value}


# --- the document -------------------------------------------------------------------- #


def parse_publication(raw: RawSnapshot, *, schema_versions: Names[str]) -> NormalizedDocument:
    """Parse one publication. Raises ParseError for anything that is not a readable
    publication of a collection in scope, with its own metadata record."""
    ref = raw.ref
    record = _Record.from_hints(ref.hints.get("metadata"))
    code = ref.hints.get("collection")
    collection = IN_SCOPE.get(code) if isinstance(code, str) else None
    if collection is None:
        msg = f"{ref.native_id}: collection {code!r} is not one nl_op collects"
        raise ParseError(msg)

    body, dtd_declared = without_dtd(raw.body)
    root = read_xml(body, "publication")
    source_format = SOURCE_FORMAT
    if stop.is_stop(root):
        source_format, schema = STOP_FORMAT, stop.schema_name(root)
    elif root.tag == ROOT:
        location = root.get(XSI_LOCATION)
        if location:
            schema = schema_from_location(location)
        elif dtd_declared:
            schema = DTD_SCHEMA
        elif not _sniffed_as_parsed(body, root):
            msg = (
                f"{ref.native_id} may declare a schema nl_op does not read: a schema "
                "location in another attribute, or a root start tag past the first bytes"
            )
            raise ParseError(msg)
        elif _is_insolvency_list(collection.code, record):
            schema = INSOLVENCY_LIST
        elif _is_partly_insolvency_list(record):
            msg = (
                f"{ref.native_id} declares no schema and is partly a Staatscourant insolvency "
                f"list, which needs the whole rule (rubriek {INSOLVENCY_RUBRIEK!r}, "
                f"configuratie {INSOLVENCY_CONFIGURATION})"
            )
            raise ParseError(msg)
        elif collection.code == UNDECLARED_COLLECTION:
            schema = UNDECLARED_PUBLICATION
        else:
            msg = (
                f"{ref.native_id} declares no schema, and only a Staatscourant publication "
                "may (an insolvency list or another notice)"
            )
            raise ParseError(msg)
    elif sdu.is_sdu(root):
        if collection.code != sdu.COLLECTIONS[root.tag]:
            msg = (
                f"{ref.native_id}: a pre-2009 <{root.tag}> file belongs to the "
                f"{sdu.COLLECTIONS[root.tag]!r} collection, not to {collection.code!r}"
            )
            raise ParseError(msg)
        if not _sniffed_as_parsed(body, root):
            msg = (
                f"{ref.native_id} may declare a schema nl_op does not read: a schema "
                "location, or a root start tag past the first bytes"
            )
            raise ParseError(msg)
        if not _sdu_version_agrees(body, root):
            msg = (
                f"{ref.native_id}: a pre-2009 <{root.tag}> file is read only in its DTD "
                f"version {sdu.VERSIONS[root.tag]!r} (the first frontm/versie/@dtd, within "
                "the first bytes)"
            )
            raise ParseError(msg)
        schema = sdu.SCHEMAS[root.tag]
    elif root.tag == TANGELO_ROOT:
        msg = f"{ref.native_id}: {TANGELO_REFUSED}"
        raise ParseError(msg)
    else:
        msg = f"not an officiele-publicatie: the root element is <{root.tag}>"
        raise ParseError(msg)
    if schema not in schema_versions:
        known = ", ".join(schema_versions)
        msg = f"{ref.native_id} declares the schema {schema!r}, which nl_op does not know ({known})"
        raise ParseError(msg)

    identifier = record.first("DC.identifier")
    if identifier != ref.native_id:
        msg = f"the metadata record is for {identifier!r}, not for {ref.native_id!r}"
        raise ParseError(msg)
    available, issued = record.first("DCTERMS.available"), record.first("DCTERMS.issued")
    published = available or issued
    if published is None:
        msg = f"{identifier}: the metadata has no publication date (DCTERMS.available or issued)"
        raise ParseError(msg)
    published_on = _date(published, "publication date")

    marked = False
    if source_format == STOP_FORMAT:
        text, marked = stop.to_publication_body(root, identifier)
    elif sdu.is_sdu(root):
        text = sdu.to_publication_body(root)
    else:
        text = _body(root)
    tables.place_cells(text)
    builder = _Builder(marked=marked)
    builder.walk(text)
    provisions = builder.finish()
    if not provisions:
        msg = f"{identifier}: the publication has no text"
        raise ParseError(msg)

    types = {
        scheme: content
        for scheme, content in record.by_scheme("DC.type").items()
        if scheme != "OVERHEID.Informatietype"
    }
    dossier, number = (
        record.first("OVERHEIDop.dossiernummer"),
        record.first("OVERHEIDop.ondernummer"),
    )
    aliases = [Alias(scheme="op", value=identifier)]
    if collection.code == "kst" and dossier and number:
        aliases.append(Alias(scheme="kamerstuk", value=f"{dossier}-{number}"))
    work_metadata: dict[str, JsonValue] = {
        "collection": collection.code,
        "publication_name": record.first("OVERHEIDop.publicationName"),
        "document_types": dict(types),
    }
    work_metadata |= _optional(
        iter(
            [
                ("dossier", dossier),
                ("dossier_title", record.first("OVERHEIDop.dossiertitel")),
                ("vraagnummer", record.first("OVERHEIDop.vraagnummer")),
                ("vergaderjaar", record.first("OVERHEIDop.vergaderjaar")),
                ("verdragnummer", record.first("OVERHEIDop.verdragnummer")),
                ("requires", record.first("DCTERMS.requires")),
                ("creator", record.first("DC.creator")),
            ]
        )
    )
    expression_metadata: dict[str, JsonValue] = _optional(
        iter(
            [
                ("issued", issued),
                ("available", available),
                ("group", _hint(ref.hints.get("group"))),
                ("version", _hint(ref.hints.get("version"))),
                ("document_status", record.first("OVERHEIDop.documentStatus")),
            ]
        )
    )
    if marked:
        expression_metadata[MARKED_CHANGES] = True
    expression_metadata["record"] = [list(entry) for entry in record.entries]

    return NormalizedDocument(
        work=NormalizedWork(
            jurisdiction=JURISDICTION,
            native_id=identifier,
            type=collection.work_type,
            aliases=tuple(aliases),
            metadata=work_metadata,
        ),
        expression=NormalizedExpression(
            native_id=identifier,
            language=record.first("DCTERMS.language") or LANGUAGE,
            title=record.first("DC.title"),
            valid_from=published_on,
            published_on=published_on,
            gazette_ref=identifier,
            source_declared=False,
            authoritative=collection.code in AUTHORITATIVE_COLLECTIONS
            and published_on >= ELECTRONIC_AUTHENTIC_FROM,
            authentic_url=AUTHENTIC_URL.format(identifier),
            source_url=raw.source_url,
            retrieved_at=raw.retrieved_at,
            raw_sha256=raw.sha256,
            source_format=source_format,
            schema_version=schema,
            metadata=expression_metadata,
        ),
        provisions=tuple(provisions),
    )


def _hint(value: JsonValue) -> str | None:
    return value if isinstance(value, str) else None

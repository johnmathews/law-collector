"""The publication parser: one officiële-publicatie XML file plus its metadata. Pure.

A publication file (XSD `op-consolidated` 2014-05-15 or `OP` 2020-10-12) is
`<officiele-publicatie>` around a masthead `kop` and one body element named after the
collection (`staatsblad`, `staatscourant`, `kamerstuk`, `handelingen`, `kamervragen`,
`tractatenblad`). Its own `<metadata>` holds only a pointer to the metadata record, which
`fetch` downloads and passes in `DocRef.hints["metadata"]` as `[name, scheme, content]`
entries (docs/sources/nl-op.md §3).

One publication is one work with one expression. Provisions (§5 of the doc):

- each outermost `artikel`, `divisie`, `vraag`, `antwoord` and `spreekbeurt` is a unit
  provision, `<tag>-<number>` or `<tag>@<position>`;
- the text around the units becomes numbered blocks `tekst-1`, `tekst-2`, ... in order,
  so a publication without units (a motion, a notice) is one provision, `tekst-1`.

`authoritative` is true for the three gazettes, whose electronic edition has been the
authentic, legally binding one since 1 July 2009, and false for the parliamentary papers,
which promulgate nothing (`AUTHORITATIVE_COLLECTIONS`, docs/sources/nl-op.md §5).
"""

import re
from collections.abc import Collection as Names
from collections.abc import Iterator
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
from lawc.collectors.nl_op.collections import IN_SCOPE

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element

SOURCE_FORMAT = "op-xml"
LANGUAGE = "nl"
JURISDICTION = "NL"
ROOT = "officiele-publicatie"
METADATA_ROOT = "metadata_gegevens"
AUTHENTIC_URL = "https://zoek.officielebekendmakingen.nl/{}.html"  # a link; never requested
XSI_LOCATION = "{http://www.w3.org/2001/XMLSchema-instance}noNamespaceSchemaLocation"
_SCHEMA_BYTES = re.compile(rb'noNamespaceSchemaLocation="([^"]+)"')
_SNIFF_BYTES = 4096
AUTHORITATIVE_COLLECTIONS = frozenset({"stb", "stcrt", "trb"})
"""The Staatsblad, Staatscourant and Tractatenblad: promulgation gazettes, authentic in
their electronic edition since 1 July 2009 (Bekendmakingswet as amended by the Wet
elektronische bekendmaking). Kamerstukken, Handelingen and Kamervragen are not."""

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


def schema_from_location(location: str) -> str:
    """`<directory>/<version>` from an XSD URL (`.../OP/2020-10-12/xsd/OP.xsd` gives
    `OP/2020-10-12`); the whole location when it has another shape, so drift still shows."""
    parts = urlsplit(location.strip()).path.split("/")
    if len(parts) >= 4 and parts[-2] == "xsd" and parts[-4] and parts[-3]:
        return f"{parts[-4]}/{parts[-3]}"
    return location.strip()


def declared_schema(body: bytes) -> str | None:
    """The XSD version a publication file declares, read from its first bytes without
    parsing; None when it declares none."""
    match = _SCHEMA_BYTES.search(body[:_SNIFF_BYTES])
    if match is None:
        return None
    return schema_from_location(match.group(1).decode("utf-8", errors="replace"))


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


def _row(row: "Element") -> str:
    cells = [plain_text(entry) for entry in row.iter("entry")]
    return " | ".join(cell for cell in cells if cell)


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
    """Collects the provisions of one body, in document order."""

    def __init__(self) -> None:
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
        key = _key(number)
        path = f"{tag}-{re.sub(r'\s+', '-', key)}" if key else ""
        if not path or path in self._paths:
            path = f"{tag}@{self._positions[tag]}"
        self._add(path, key or None, heading or None, text)

    def _add(self, path: str, number: str | None, heading: str | None, text: str) -> None:
        self._paths.add(path)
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

    root = read_xml(raw.body, "publication")
    if root.tag != ROOT:
        msg = f"not an officiele-publicatie: the root element is <{root.tag}>"
        raise ParseError(msg)
    location = root.get(XSI_LOCATION)
    schema = schema_from_location(location) if location else None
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

    builder = _Builder()
    builder.walk(_body(root))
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
            authoritative=collection.code in AUTHORITATIVE_COLLECTIONS,
            authentic_url=AUTHENTIC_URL.format(identifier),
            source_url=raw.source_url,
            retrieved_at=raw.retrieved_at,
            raw_sha256=raw.sha256,
            source_format=SOURCE_FORMAT,
            schema_version=schema,
            metadata=expression_metadata,
        ),
        provisions=tuple(provisions),
    )


def _hint(value: JsonValue) -> str | None:
    return value if isinstance(value, str) else None

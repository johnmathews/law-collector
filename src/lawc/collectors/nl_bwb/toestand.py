"""The BWB-toestand parser: one toestand XML file to one `NormalizedDocument`. Pure.

A toestand file (XSD `BWB-toestand/2016-1`) holds one consolidated version of one
regulation: `<toestand bwb-id=... inwerkingtreding=...>` around `<wetgeving soort=...>`,
which holds the title (`intitule`, `citeertitel`) and the text, nested in containers
(book, chapter, title, division, section, treaty text) down to articles.

Provisions: every element with a `bwb-ng-variabel-deel` attribute (BWB's own stable
location of a unit, such as `/Hoofdstuk1/Artikel1`) that is not a container, a title or
a reference. That is each article, each preamble (`aanhef`), closing formula, appendix
and free text block. Containers are walked through; their own headings are not
provisions. `meta-data` (sources, Juriconnect lists) never reaches the text.

The file states its start date but not its end: the inclusive einddatum comes from the
manifest, through `DocRef.hints` (docs/sources/nl-bwb.md §3).
"""

import re
from collections.abc import Collection, Iterator, Mapping
from datetime import date
from typing import TYPE_CHECKING

from pydantic import JsonValue

from lawc.collectors.base import NormalizedDocument, ParseError, RawSnapshot
from lawc.collectors.nl_bwb._xml import plain_text, read_xml
from lawc.collectors.nl_bwb.manifest import valid_to_from_einddatum

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element

SOURCE_FORMAT = "bwb-toestand-xml"
LANGUAGE = "nl"
PATH = "bwb-ng-variabel-deel"
XSI_LOCATION = "{http://www.w3.org/2001/XMLSchema-instance}noNamespaceSchemaLocation"
SCHEMA = re.compile(r"/BWB-toestand/[^/\"\s]+/xsd/(toestand_[^/\"\s]+?)\.xsd")
_SCHEMA_BYTES = re.compile(rb"/BWB-toestand/[^/\"\s]+/xsd/(toestand_[^/\"\s]+?)\.xsd")
_VAST_DEEL = re.compile(r"/id/([^/]+)/(\d{4}-\d{2}-\d{2})/(\d+)/?$")
_SNIFF_BYTES = 4096

# Elements with a stable path that group provisions: walked through, never provisions.
CONTAINERS = frozenset(
    {
        "wetgeving",
        "wet-besluit",
        "regeling",
        "regeling-tekst",
        "wettekst",
        "verdrag",
        "verdragtekst",
        "vrije-tekst",
        "circulaire",
        "circulaire-tekst",
        "boek",
        "deel",
        "hoofdstuk",
        "titeldeel",
        "afdeling",
        "paragraaf",
        "sub-paragraaf",
        "subparagraaf",
    }
)
# Never walked into while looking for provisions.
_NOT_TEXT = frozenset(
    {
        "meta-data",
        "kop",
        "intitule",
        "citeertitel",
        "bwb-inputbestand",
        "bwb-wijzigingen",
        "redactionele-correcties",
    }
)
_REFERENCES = frozenset({"intref", "extref"})
# Inside a provision's text: inline elements continue the line; numbers prefix the next one.
_INLINE = frozenset(
    {
        "nadruk",
        "extref",
        "intref",
        "sup",
        "sub",
        "redactie",
        "term",
        "afkorting",
        "nootref",
        "voornaam",
        "achternaam",
        "tussenvoegsel",
        "titulatuur",
    }
)
_NUMBERS = frozenset({"lidnr", "li.nr", "noot.nr"})


def declared_schema(body: bytes) -> str | None:
    """The XSD version a toestand file declares (`toestand_2016-1`), read from its first
    bytes without parsing; None when it declares none."""
    match = _SCHEMA_BYTES.search(body[:_SNIFF_BYTES])
    return match.group(1).decode("ascii", errors="replace") if match else None


class _Lines:
    """Collects a provision's text as lines: one per paragraph, member, list item, row."""

    def __init__(self) -> None:
        self.lines: list[str] = []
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

    def flush(self) -> None:
        line = " ".join("".join(self._buffer).split())
        self._buffer.clear()
        if line:
            if self._prefix:
                line, self._prefix = f"{self._prefix} {line}", ""
            self.lines.append(line)


def _render(element: "Element", out: _Lines, *, skip: frozenset[str] = frozenset()) -> None:
    """Render `element`'s content into `out`; direct children tagged `skip` are left out."""
    out.text(element.text)
    for child in element:
        tag = child.tag
        if tag == "meta-data" or tag in skip:
            pass
        elif tag in _NUMBERS:
            out.number(plain_text(child))
        elif tag in _INLINE:
            _render(child, out)
        elif tag == "row":
            out.flush()
            cells = [_cell(entry) for entry in child.iter("entry")]
            if any(cells):  # layout rows with no text at all are left out
                out.text(" | ".join(cells))
                out.flush()
        else:
            out.flush()
            _render(child, out)
            out.flush()
        out.text(child.tail)


def _cell(entry: "Element") -> str:
    lines = _Lines()
    _render(entry, lines)
    lines.flush()
    return " ".join(lines.lines)


def _provisions(element: "Element") -> Iterator["Element"]:
    """The provision elements under `element`, in document order."""
    for child in element:
        if child.tag in _NOT_TEXT or child.tag in _REFERENCES:
            continue
        if child.get(PATH) is None or child.tag in CONTAINERS:
            yield from _provisions(child)
        else:
            yield child


def _juriconnect(element: "Element") -> str | None:
    for jci in element.iterfind("meta-data/jcis/jci"):
        if jci.get("versie") == "1.3" and jci.get("korte-verwijzing"):
            return jci.get("korte-verwijzing")
    return None


def _date(value: str | None, what: str) -> date:
    try:
        return date.fromisoformat((value or "").strip())
    except ValueError as error:
        msg = f"unreadable {what} {value!r}"
        raise ParseError(msg) from error


def _label(root: "Element", bwb_id: str, hints: Mapping[str, JsonValue]) -> str:
    """The toestand's label (`2025-12-05_0`), from the file's `bwb-ng-vast-deel`."""
    match = _VAST_DEEL.search(root.get("bwb-ng-vast-deel", ""))
    if match is not None:
        if match.group(1) != bwb_id:
            msg = f"bwb-ng-vast-deel names {match.group(1)}, but the file is {bwb_id}"
            raise ParseError(msg)
        return f"{match.group(2)}_{match.group(3)}"
    label = hints.get("label")
    if isinstance(label, str) and label:
        return label
    msg = f"{bwb_id}: no toestand label in bwb-ng-vast-deel or in the reference"
    raise ParseError(msg)


def _title(wetgeving: "Element") -> str | None:
    citations = wetgeving.findall("citeertitel")
    official = [c for c in citations if c.get("status") == "officieel"] or citations
    for candidate in [*official, *wetgeving.findall("intitule")]:
        title = plain_text(candidate, exclude=frozenset({"meta-data"}))
        if title:
            return title
    return None


def parse_toestand(raw: RawSnapshot, *, schema_versions: Collection[str]) -> NormalizedDocument:
    """Parse one toestand file. ParseError for anything that is not one this parser knows."""
    root = read_xml(raw.body, "toestand file")
    bwb_id = root.get("bwb-id", "")
    if root.tag != "toestand" or not bwb_id:
        msg = f"not a BWB toestand: the root element is <{root.tag}>, with no bwb-id"
        raise ParseError(msg)
    location = root.get(XSI_LOCATION, "")
    schema = SCHEMA.search(location)
    if schema is None:
        msg = f"{bwb_id}: declares no BWB-toestand schema (xsi location {location!r})"
        raise ParseError(msg)
    version = schema.group(1)
    if version not in schema_versions:
        known = ", ".join(sorted(schema_versions))
        msg = f"{bwb_id}: declares schema {version}, which this parser does not know ({known})"
        raise ParseError(msg)
    wetgeving = root.find("wetgeving")
    if wetgeving is None or not wetgeving.get("soort"):
        msg = f"{bwb_id}: no <wetgeving soort=...> element"
        raise ParseError(msg)

    hints = raw.ref.hints
    label = _label(root, bwb_id, hints)
    valid_from = _date(root.get("inwerkingtreding"), "inwerkingtreding")
    einddatum = hints.get("einddatum")
    if not isinstance(einddatum, str):
        msg = (
            f"{bwb_id}_{label}: the reference carries no einddatum hint; discovery must copy "
            "it from the manifest (the file does not state it)"
        )
        raise ParseError(msg)
    valid_to = valid_to_from_einddatum(einddatum)
    if valid_to is not None and valid_to <= valid_from:
        msg = f"{bwb_id}_{label}: einddatum {einddatum} is before inwerkingtreding {valid_from}"
        raise ParseError(msg)

    provisions: list[dict[str, str | None]] = []
    references: dict[str, JsonValue] = {}
    for element in _provisions(wetgeving):
        path = element.get(PATH, "")
        kop = element.find("kop")
        nr = kop.find("nr") if kop is not None else None
        number = plain_text(nr) if nr is not None else ""
        titel = kop.find("titel") if kop is not None else None
        heading = (
            plain_text(titel, exclude=frozenset({"meta-data", "noot"})) if titel is not None else ""
        )
        lines = _Lines()
        _render(element, lines, skip=frozenset({"kop"}))
        lines.flush()
        provisions.append(
            {
                "path": path,
                "number": number or None,
                "heading": heading or None,
                "text": "\n".join(lines.lines),
            }
        )
        reference = _juriconnect(element)
        if reference is not None:
            references[path] = reference

    work_reference = _juriconnect(wetgeving) or f"jci1.3:c:{bwb_id}"
    metadata: dict[str, JsonValue] = {"einddatum": einddatum, "xsd": location}
    for key in ("zichtdatum_start", "zichtdatum_eind"):
        if isinstance(hints.get(key), str):
            metadata[key] = hints[key]
    metadata["juriconnect"] = references
    return NormalizedDocument.model_validate(
        {
            "work": {
                "jurisdiction": "NL",
                "native_id": bwb_id,
                "type": wetgeving.get("soort"),
                "aliases": [
                    {"scheme": "bwb", "value": bwb_id},
                    {"scheme": "juriconnect", "value": work_reference},
                ],
            },
            "expression": {
                "native_id": f"{bwb_id}_{label}",
                "language": LANGUAGE,
                "title": _title(wetgeving),
                "valid_from": valid_from,
                "valid_to": valid_to,
                "source_declared": True,
                "authoritative": False,
                "source_url": raw.source_url,
                "retrieved_at": raw.retrieved_at,
                "raw_sha256": raw.sha256,
                "source_format": SOURCE_FORMAT,
                "schema_version": version,
                "metadata": metadata,
            },
            "provisions": provisions,
        }
    )

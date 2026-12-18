"""A BWB manifest: one file per regulation listing every toestand it has.

For each toestand (`<expression label="2023-02-22_0">`) the manifest gives its start
(`datum_inwerkingtreding`), its inclusive end (`einddatum`, `9999-12-31` while open),
when its entry last changed (`tijdstip_laatste_wijziging`), the SHA-512 and size in bytes
of its XML file (`hashcode`, `size`), and whether that file was deleted (`_deleted`).
Pure: bytes in, records out.

The size matters for files the repository re-rendered (most in October 2017) without
updating their entries: hash and size both describe the old file, which the fetch layer
recognises as a stale entry (docs/sources/nl-bwb.md §4.1).
"""

from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING

from pydantic import JsonValue

from lawc.collectors.base import ParseError
from lawc.collectors.nl_bwb._xml import read_xml

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element

OPEN_END = "9999-12-31"


def label_order(label: str) -> tuple[str, int]:
    """Sort key of a toestand label: its date, then its sequence number as a number."""
    day, _, sequence = label.rpartition("_")
    if day and sequence.isascii() and sequence.isdigit():
        return (day, int(sequence))
    return (label, -1)


def valid_to_from_einddatum(einddatum: str) -> date | None:
    """The half-open `valid_to` for an inclusive einddatum: the day after; None while open."""
    try:
        last = date.fromisoformat(einddatum.strip())
    except ValueError as error:
        msg = f"einddatum {einddatum!r} is not an ISO date"
        raise ParseError(msg) from error
    if einddatum.strip() == OPEN_END:
        return None
    return last + timedelta(days=1)


@dataclass(frozen=True, slots=True)
class ManifestExpression:
    """One toestand as the manifest lists it."""

    label: str
    inwerkingtreding: str | None
    einddatum: str | None
    zichtdatum_start: str | None
    zichtdatum_eind: str | None
    modified: datetime | None  # tijdstip_laatste_wijziging, in UTC
    sha512: str | None
    deleted: bool
    size: int | None = None  # the XML file's declared size in bytes

    def hints(self) -> dict[str, JsonValue]:
        """What `parse` needs from the manifest, for `DocRef.hints` (None values left out)."""
        values: dict[str, str | None] = {
            "label": self.label,
            "inwerkingtreding": self.inwerkingtreding,
            "einddatum": self.einddatum,
            "zichtdatum_start": self.zichtdatum_start,
            "zichtdatum_eind": self.zichtdatum_eind,
        }
        return {key: value for key, value in values.items() if value is not None}


@dataclass(frozen=True, slots=True)
class Manifest:
    bwb_id: str
    expressions: tuple[ManifestExpression, ...]  # in label order

    def get(self, label: str) -> ManifestExpression | None:
        return next((e for e in self.expressions if e.label == label), None)


def _field(node: "Element | None", path: str) -> str | None:
    if node is None:
        return None
    value = (node.findtext(path) or "").strip()
    return value or None


def _timestamp(value: str | None, where: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as error:
        msg = f"{where}: unreadable tijdstip_laatste_wijziging {value!r}"
        raise ParseError(msg) from error
    return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _size(value: str | None) -> int | None:
    """The declared size, or None when absent or not a whole number of bytes (then a hash
    mismatch fails the fetch, as without a size)."""
    if value is None or not value.isascii() or not value.isdigit():
        return None
    return int(value)


def parse_manifest(body: bytes) -> Manifest:
    """Every toestand in the manifest, in label order."""
    root = read_xml(body, "manifest")
    bwb_id = root.get("label", "")
    if root.tag != "work" or not bwb_id:
        msg = f"not a BWB manifest: the root element is <{root.tag}>, not <work label=...>"
        raise ParseError(msg)
    expressions: list[ManifestExpression] = []
    for element in root.iterfind("expression"):
        label = element.get("label", "")
        where = f"manifest of {bwb_id}, toestand {label or '(no label)'}"
        if not label:
            raise ParseError(f"{where}: an expression without a label")
        metadata = element.find("metadata")
        xml = element.find("manifestation[@label='xml']")
        item = xml.find("item") if xml is not None else None

        expressions.append(
            ManifestExpression(
                label=label,
                inwerkingtreding=_field(metadata, "datum_inwerkingtreding"),
                einddatum=_field(metadata, "einddatum"),
                zichtdatum_start=_field(metadata, "zichtdatum_start"),
                zichtdatum_eind=_field(metadata, "zichtdatum_eind"),
                modified=_timestamp(_field(metadata, "tijdstip_laatste_wijziging"), where),
                sha512=_field(xml, "metadata/hashcode"),
                deleted=item is not None and item.get("_deleted", "false").lower() == "true",
                size=_size(_field(xml, "metadata/size")),
            )
        )
    expressions.sort(key=lambda expression: label_order(expression.label))
    return Manifest(bwb_id, tuple(expressions))

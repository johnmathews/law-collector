"""nl_op's two change signals: the repository's daily event files and SRU day slices.

- An **event file** (`officielepublicaties/_events/<day>.xml`) lists every manifestation
  (xml, html, odt, pdf, metadata, metadataowms) added (`Toegevoegd`) or removed
  (`Verwijderd`) in the repository that day, not in time order. Its `itempath` is
  `<collection>/<group>/<identifier>/<version>/<manifestation>`. It is the only signal
  that reports withdrawals (F6).
- An **SRU page** (`repository.overheid.nl/sru`, SRU 2.0) lists one record per
  publication modified on a day, with its publication name and the URL of each of its
  manifestations, so it says whether the publication has an XML. It reports no deletions.

Both readers are pure: bytes in, records out. A malformed file is a `ParseError`, which
breaks the route that read it, so self-healing can switch routes.
"""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from lawc.collectors.base import ParseError
from lawc.collectors.nl_bwb._xml import read_xml

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element

ADDED, REMOVED = "Toegevoegd", "Verwijderd"
XML = "xml"
SRU_NS = {
    "sru": "http://docs.oasis-open.org/ns/search-ws/sruResponse",
    "dcterms": "http://purl.org/dc/terms/",
    "gzd": "http://standaarden.overheid.nl/sru",
    "w": "http://standaarden.overheid.nl/wetgeving/",
}
_SRU_ROOT = "{http://docs.oasis-open.org/ns/search-ws/sruResponse}searchRetrieveResponse"
_TIME = re.compile(r"^(\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})?$")
_FRBR = "/frbr/officielepublicaties/"


# --- event files -------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class Event:
    """One line of an event file: one manifestation of one publication added or removed."""

    collection: str
    group: str
    identifier: str
    version: str
    manifestation: str
    action: str
    at: datetime  # the day of the file plus `time_created`, in UTC


@dataclass(frozen=True, slots=True)
class PublicationState:
    """One publication as the event files leave it: each manifestation's last action."""

    collection: str
    group: str
    identifier: str
    version: str
    last: dict[str, tuple[str, datetime]]

    @property
    def xml_action(self) -> str | None:
        """The XML manifestation's last action, or None when no event touched it."""
        entry = self.last.get(XML)
        return entry[0] if entry is not None else None

    @property
    def last_at(self) -> datetime:
        """When the publication's last event happened."""
        return max(at for _, at in self.last.values())


def _event_time(day: str, value: str) -> datetime:
    match = _TIME.match(value.strip())
    if match is None:
        msg = f"event file {day}: unreadable time_created {value!r}"
        raise ParseError(msg)
    clock, fraction, zone = match.groups()
    micro = (fraction or "0")[:6].ljust(6, "0")
    offset = "+00:00" if zone in (None, "Z") else zone
    try:
        return datetime.fromisoformat(f"{day}T{clock}.{micro}{offset}").astimezone(UTC)
    except ValueError as error:
        msg = f"event file {day}: unreadable time_created {value!r}: {error}"
        raise ParseError(msg) from error


def parse_event_file(body: bytes) -> list[Event]:
    """The events of one event file, in file order."""
    root = read_xml(body, "event file")
    if root.tag != "events":
        msg = f"not an event file: the root element is <{root.tag}>, not <events>"
        raise ParseError(msg)
    day = root.get("dag", "")
    try:
        date.fromisoformat(day)
    except ValueError as error:
        msg = f"event file: unreadable dag {day!r}"
        raise ParseError(msg) from error
    events: list[Event] = []
    for element in root.iter("event"):
        path = element.get("itempath", "")
        parts = path.split("/")
        if len(parts) != 5 or not all(parts):
            msg = f"event file {day}: an event with an unreadable itempath {path!r}"
            raise ParseError(msg)
        action = element.get("action", "")
        if action not in (ADDED, REMOVED):
            msg = f"event file {day}: unknown action {action!r} for {path}"
            raise ParseError(msg)
        collection, group, identifier, version, manifestation = parts
        at = _event_time(day, element.get("time_created", ""))
        events.append(Event(collection, group, identifier, version, manifestation, action, at))
    return events


def latest_states(events: Iterable[Event]) -> dict[str, PublicationState]:
    """Each publication's state after all `events`, ordered by time (files are not).

    A manifestation removed and then added again counts as present. Publications come in
    the order of their first event by time.
    """
    states: dict[str, PublicationState] = {}
    for event in sorted(events, key=lambda e: e.at):
        state = states.get(event.identifier)
        if state is None:
            state = PublicationState(
                event.collection, event.group, event.identifier, event.version, {}
            )
            states[event.identifier] = state
        state.last[event.manifestation] = (event.action, event.at)
    return states


# --- SRU ---------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class SruRecord:
    """One SRU record: a publication, where it lives, and whether it has an XML."""

    identifier: str
    collection: str
    group: str
    version: str
    has_xml: bool
    publication_name: str | None
    modified: datetime | None


@dataclass(frozen=True, slots=True)
class SruPage:
    total: int
    next_position: int | None
    records: tuple[SruRecord, ...]


def _location(url: str, identifier: str) -> tuple[str, str, str]:
    """(collection, group, version) from a manifestation URL of the publication."""
    path = urlsplit(url).path
    _, found, rest = path.partition(_FRBR)
    parts = rest.split("/")
    # <collection>/<group>/<identifier>/<version>/<manifestation>/<file>
    if not found or len(parts) != 6 or parts[2] != identifier or not all(parts):
        msg = f"SRU record {identifier or '(no identifier)'}: unreadable location {url!r}"
        raise ParseError(msg)
    return parts[0], parts[1], parts[3]


def _timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _record(element: "Element") -> SruRecord:
    identifier = (element.findtext(".//dcterms:identifier", "", SRU_NS) or "").strip()
    main = (element.findtext(".//gzd:enrichedData/gzd:url", "", SRU_NS) or "").strip()
    xml_urls = [
        (item.text or "").strip()
        for item in element.iterfind(".//gzd:enrichedData/gzd:itemUrl", SRU_NS)
        if item.get("manifestation") == XML
    ]
    collection, group, version = _location(xml_urls[0] if xml_urls else main, identifier)
    name = element.findtext(".//w:publicatienaam", None, SRU_NS)
    return SruRecord(
        identifier=identifier,
        collection=collection,
        group=group,
        version=version,
        has_xml=bool(xml_urls),
        publication_name=name.strip() if name else None,
        modified=_timestamp(element.findtext(".//gzd:enrichedData/gzd:timestamp", None, SRU_NS)),
    )


def parse_sru_page(body: bytes) -> SruPage:
    """One page of an SRU 2.0 searchRetrieve answer. SRU diagnostics are a ParseError."""
    root = read_xml(body, "SRU response")
    if root.tag != _SRU_ROOT:
        msg = f"not an SRU 2.0 searchRetrieveResponse: the root element is <{root.tag}>"
        raise ParseError(msg)
    diagnostics = root.find("sru:diagnostics", SRU_NS)
    if diagnostics is not None:
        message = " ".join("".join(diagnostics.itertext()).split())
        msg = f"SRU refused the query: {message or 'a diagnostic without a message'}"
        raise ParseError(msg)
    total_text = (root.findtext("sru:numberOfRecords", "", SRU_NS) or "").strip()
    next_text = (root.findtext("sru:nextRecordPosition", "", SRU_NS) or "").strip()
    if not total_text.isdigit() or (next_text and not next_text.isdigit()):
        msg = (
            f"SRU response: unreadable numberOfRecords {total_text!r} "
            f"or nextRecordPosition {next_text!r}"
        )
        raise ParseError(msg)
    records = tuple(_record(record) for record in root.iterfind("sru:records/sru:record", SRU_NS))
    return SruPage(int(total_text), int(next_text) if next_text else None, records)


def identifier_query(identifier: str) -> str:
    """The CQL query for one publication, by its identifier (`stcrt-2026-46054`)."""
    return f'c.product-area==officielepublicaties AND dt.identifier=="{identifier}"'


def day_query(day: date, names: Sequence[str]) -> str:
    """The CQL query for one day slice over the given publication names."""
    either = " OR ".join(f'w.publicatienaam=="{name}"' for name in names)
    return f"c.product-area==officielepublicaties AND dt.modified=={day.isoformat()} AND ({either})"

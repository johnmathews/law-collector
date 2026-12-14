"""The BWB's two change signals: the repository's daily event files and SRU search pages.

- An **event file** (`bwb/_events/<day>.xml`) lists every toestand file added
  (`Toegevoegd`) or removed (`Verwijderd`) in the repository that day, not in time order.
  It does not report an einddatum set on an older toestand.
- An **SRU page** (`zoekservice.overheid.nl/sru/Search`, `x-connection=BWB`) lists one
  record per toestand whose record changed, with its dates and file location, including
  older toestanden whose einddatum was set (F14). It does not report deletions.

Both readers are pure: bytes in, records out. A malformed file is a `ParseError`, which
breaks the route that read it, so self-healing can switch routes.
"""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from lawc.collectors.base import ParseError
from lawc.collectors.nl_bwb._xml import read_xml

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element

ADDED, REMOVED = "Toegevoegd", "Verwijderd"
SRW = "{http://www.loc.gov/zing/srw/}"
_NS = {
    "srw": "http://www.loc.gov/zing/srw/",
    "dcterms": "http://purl.org/dc/terms/",
    "bwb": "http://standaarden.overheid.nl/bwb/terms/",
}
_TIME = re.compile(r"^(\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})?$")


# --- event files -------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class Event:
    """One line of an event file: a toestand file added or removed, and when."""

    bwb_id: str
    label: str
    action: str
    at: datetime  # the day of the file plus `time_created`, in UTC

    @property
    def key(self) -> tuple[str, str]:
        return (self.bwb_id, self.label)


def _event_time(day: str, value: str) -> datetime:
    match = _TIME.match(value.strip())
    if match is None or not day:
        msg = f"event file {day or '(no dag)'}: unreadable time_created {value!r}"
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
        msg = f"not a BWB event file: the root element is <{root.tag}>, not <events>"
        raise ParseError(msg)
    day = root.get("dag", "")
    events: list[Event] = []
    for element in root.iter("event"):
        path = element.get("itempath", "")
        parts = path.split("/")
        action = element.get("action", "")
        if len(parts) < 2 or not parts[0] or not parts[1]:
            msg = f"event file {day}: an event with an unreadable itempath {path!r}"
            raise ParseError(msg)
        if action not in (ADDED, REMOVED):
            msg = f"event file {day}: unknown action {action!r} for {path}"
            raise ParseError(msg)
        events.append(
            Event(parts[0], parts[1], action, _event_time(day, element.get("time_created", "")))
        )
    return events


def latest_actions(events: Iterable[Event]) -> dict[tuple[str, str], str]:
    """Each toestand's last action, by time: a removal followed by an addition is present."""
    ordered = sorted(events, key=lambda event: event.at)
    return {event.key: event.action for event in ordered}


# --- SRU ---------------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class SruRecord:
    """One SRU record: one toestand, its validity as SRU gives it, and its file."""

    bwb_id: str
    label: str
    valid_from: date | None
    einddatum: str | None  # inclusive, as the source gives it; 9999-12-31 is open
    url: str


@dataclass(frozen=True, slots=True)
class SruPage:
    total: int
    next_position: int | None
    records: tuple[SruRecord, ...]


def _date(value: str | None) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError as error:
        msg = f"SRU record: unreadable date {value!r}"
        raise ParseError(msg) from error


def _record(element: "Element") -> SruRecord:
    url = (element.findtext(".//bwb:locatie_toestand", "", _NS) or "").strip()
    bwb_id = (element.findtext(".//dcterms:identifier", "", _NS) or "").strip()
    parts = urlsplit(url).path.split("/")
    # .../bwb/<BWB-id>/<label>/xml/<file>
    if not bwb_id or len(parts) < 5 or parts[-4] != bwb_id or parts[-2] != "xml":
        msg = f"SRU record for {bwb_id or '(no identifier)'}: unreadable file location {url!r}"
        raise ParseError(msg)
    end = element.findtext(".//bwb:geldigheidsperiode_einddatum", None, _NS)
    return SruRecord(
        bwb_id=bwb_id,
        label=parts[-3],
        valid_from=_date(element.findtext(".//bwb:geldigheidsperiode_startdatum", None, _NS)),
        einddatum=end.strip() if end else None,
        url=url,
    )


def parse_sru_page(body: bytes) -> SruPage:
    """One page of an SRU searchRetrieve answer. SRU diagnostics are a ParseError."""
    root = read_xml(body, "SRU response")
    if root.tag != f"{SRW}searchRetrieveResponse":
        msg = f"not an SRU searchRetrieveResponse: the root element is <{root.tag}>"
        raise ParseError(msg)
    diagnostics = root.find("srw:diagnostics", _NS)
    if diagnostics is not None:
        message = " ".join("".join(diagnostics.itertext()).split())
        msg = f"SRU refused the query: {message or 'a diagnostic without a message'}"
        raise ParseError(msg)
    total_text = root.findtext("srw:numberOfRecords", "", _NS).strip()
    next_text = root.findtext("srw:nextRecordPosition", "", _NS).strip()
    if not total_text.isdigit() or (next_text and not next_text.isdigit()):
        msg = f"SRU response: unreadable numberOfRecords {total_text!r} or nextRecordPosition"
        raise ParseError(msg)
    records = tuple(_record(record) for record in root.iterfind("srw:records/srw:record", _NS))
    return SruPage(int(total_text), int(next_text) if next_text else None, records)

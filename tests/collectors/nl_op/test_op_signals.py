"""Reading nl_op's two change signals: the repository's event files and SRU day slices."""

from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

import pytest

from lawc.collectors.base import ParseError
from lawc.collectors.nl_op.collections import IN_SCOPE
from lawc.collectors.nl_op.signals import (
    ADDED,
    REMOVED,
    day_query,
    latest_states,
    parse_event_file,
    parse_sru_page,
)

if TYPE_CHECKING:
    from tests.collectors.nl_op.conftest import Kit

# --- event files ------------------------------------------------------------------------- #


def test_the_recorded_event_file_reads_every_event_with_its_item_path(kit: "type[Kit]") -> None:
    events = parse_event_file(kit.recorded("events-2026-12-11.xml"))
    assert len(events) == 203
    first = events[0]
    assert (first.collection, first.group, first.identifier, first.version) == (
        "stcrt",
        "2026",
        "stcrt-2026-29643",
        "1",
    )
    assert (first.manifestation, first.action) == ("odt", REMOVED)
    # 00:00:05.543007 on 2026-12-11 at +01:00 is 23:00:05 UTC the evening before.
    assert first.at == datetime(2026, 12, 10, 23, 0, 5, 543007, tzinfo=UTC)
    kamerstuk = next(e for e in events if e.identifier == "kst-21501-02-3517")
    assert kamerstuk.group == "21501-02"  # a Kamerstuk's group is its dossier


def test_each_publication_keeps_each_manifestation_s_last_action(kit: "type[Kit]") -> None:
    states = latest_states(parse_event_file(kit.recorded("events-2026-12-11.xml")))
    # The text of stcrt-2026-29643 was withdrawn: xml, html and odt removed, metadata re-added.
    withdrawn = states["stcrt-2026-29643"]
    assert withdrawn.xml_action == REMOVED
    assert withdrawn.last["metadata"][0] == ADDED
    # ah-tk-20262027-621 was removed and added again: present.
    assert states["ah-tk-20262027-621"].xml_action == ADDED
    # An onopgemaakt Kamerstuk has no XML at all.
    assert states["kst-1284991"].xml_action is None
    assert states["kst-1284991"].group == "onopgemaakt"


def test_events_are_ordered_by_time_not_by_position(kit: "type[Kit]") -> None:
    body = kit.event_file(
        "2026-12-14",
        [
            ("stb/2026/stb-2026-1/1/xml", "10:00:02+01:00", ADDED),
            ("stb/2026/stb-2026-1/1/xml", "10:00:01+01:00", REMOVED),
        ],
    )
    state = latest_states(parse_event_file(body))["stb-2026-1"]
    assert state.xml_action == ADDED
    assert state.last_at == datetime(2026, 12, 14, 9, 0, 2, tzinfo=UTC)


def test_a_later_day_wins_over_an_earlier_one(kit: "type[Kit]") -> None:
    day1 = kit.event_file("2026-12-11", [("stb/2026/stb-2026-1/1/xml", "23:00:00+01:00", ADDED)])
    day2 = kit.event_file("2026-12-12", [("stb/2026/stb-2026-1/1/xml", "01:00:00+01:00", REMOVED)])
    state = latest_states(parse_event_file(day1) + parse_event_file(day2))["stb-2026-1"]
    assert state.xml_action == REMOVED


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (b"<nope/>", "not an event file"),
        (
            b'<events dag="2026-12-11"><event itempath="stb/2026" time_created="10:00:00" '
            b'action="Toegevoegd"/></events>',
            "unreadable itempath",
        ),
        (
            b'<events dag="2026-12-11"><event itempath="stb/2026/stb-2026-1/1/xml" '
            b'time_created="10:00:00" action="Veranderd"/></events>',
            "unknown action",
        ),
        (
            b'<events dag="2026-12-11"><event itempath="stb/2026/stb-2026-1/1/xml" '
            b'time_created="tien uur" action="Toegevoegd"/></events>',
            "unreadable time_created",
        ),
        (b'<!DOCTYPE html><html lang="nl"></html>', "DOCTYPE"),
    ],
)
def test_an_unreadable_event_file_is_a_parse_error(body: bytes, message: str) -> None:
    with pytest.raises(ParseError, match=message):
        parse_event_file(body)


# --- SRU ---------------------------------------------------------------------------- #


def test_the_recorded_sru_page_lists_records_and_their_manifestations(kit: "type[Kit]") -> None:
    page = parse_sru_page(kit.recorded("sru-national-2026-12-11-p1.xml"))
    assert (page.total, page.next_position, len(page.records)) == (728, 6, 5)
    by_id = {record.identifier: record for record in page.records}
    with_text = by_id["stcrt-2026-43757"]
    assert (with_text.collection, with_text.group, with_text.version) == ("stcrt", "2026", "1")
    assert with_text.has_xml
    assert with_text.publication_name == "Staatscourant"
    assert with_text.modified is not None
    assert with_text.modified.date() == date(2026, 12, 11)
    assert with_text.modified.utcoffset() is not None
    unformatted = by_id["kst-1285182"]
    assert (unformatted.collection, unformatted.group, unformatted.has_xml) == (
        "kst",
        "onopgemaakt",
        False,
    )
    # Attachments (blg) are listed under the Kamerstuk name; the collection tells them apart.
    assert by_id["blg-1276269"].collection == "blg"
    assert by_id["blg-1276269"].publication_name == "Kamerstuk"


def test_the_sunday_slice_lists_only_withdrawn_texts(kit: "type[Kit]") -> None:
    page = parse_sru_page(kit.recorded("sru-national-2026-12-13-p1.xml"))
    assert page.total == 161
    assert {record.collection for record in page.records} == {"stcrt"}
    assert not any(record.has_xml for record in page.records)


def test_an_sru_page_without_more_records_has_no_next_position(kit: "type[Kit]") -> None:
    page = parse_sru_page(kit.sru_response([]))
    assert (page.total, page.next_position, page.records) == (0, None, ())


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (
            b'<sru:searchRetrieveResponse xmlns:sru="http://docs.oasis-open.org/ns/search-ws/sruResponse">'
            b"<sru:version>2.0</sru:version><sru:numberOfRecords>0</sru:numberOfRecords>"
            b'<sru:diagnostics><diag:diagnostic xmlns:diag="http://docs.oasis-open.org/ns/search-ws/diagnostic">'
            b"<diag:message>Query syntax error</diag:message></diag:diagnostic></sru:diagnostics>"
            b"</sru:searchRetrieveResponse>",
            "Query syntax error",
        ),
        (
            b'<diagnostics><diagnostic xmlns="http://www.loc.gov/zing/srw/diagnostic/">'
            b"<message>Unsupported parameter value</message></diagnostic></diagnostics>",
            "not an SRU",
        ),
        (
            b'<sru:searchRetrieveResponse xmlns:sru="http://docs.oasis-open.org/ns/search-ws/sruResponse">'
            b"<sru:numberOfRecords>veel</sru:numberOfRecords></sru:searchRetrieveResponse>",
            "numberOfRecords",
        ),
    ],
)
def test_an_sru_diagnostic_or_odd_page_is_a_parse_error(body: bytes, message: str) -> None:
    with pytest.raises(ParseError, match=message):
        parse_sru_page(body)


def test_an_sru_record_without_a_readable_location_is_a_parse_error(kit: "type[Kit]") -> None:
    body = kit.sru_response(
        [{"id": "stb-2026-1", "collection": "stb", "group": "2026", "name": "x"}]
    )
    broken = body.replace(b"/frbr/officielepublicaties/", b"/elders/")
    with pytest.raises(ParseError, match="location"):
        parse_sru_page(broken)


def test_the_day_query_slices_one_day_over_the_seven_collections() -> None:
    query = day_query(date(2026, 12, 11), [c.publication_name for c in IN_SCOPE.values()])
    assert query.startswith(
        "c.product-area==officielepublicaties AND dt.modified==2026-12-11 AND ("
    )
    assert 'w.publicatienaam=="Kamervragen (Aanhangsel)"' in query
    assert query.count(" OR ") == 6
    single = day_query(date(2026, 12, 11), ["Staatsblad"])
    assert single.endswith('AND (w.publicatienaam=="Staatsblad")')

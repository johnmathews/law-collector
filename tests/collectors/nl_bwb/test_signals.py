"""Reading the BWB's change signals and manifests: event files, SRU pages, manifests."""

from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

import pytest

from lawc.collectors.base import ParseError
from lawc.collectors.nl_bwb.manifest import label_order, parse_manifest, valid_to_from_einddatum
from lawc.collectors.nl_bwb.signals import latest_actions, parse_event_file, parse_sru_page

if TYPE_CHECKING:
    from tests.collectors.nl_bwb.conftest import Kit

# --- event files ------------------------------------------------------------------------- #


def test_the_recorded_event_file_reads_as_68_events_in_14_regulations(kit: "type[Kit]") -> None:
    events = parse_event_file(kit.recorded("events-2026-12-11.xml"))
    assert len(events) == 68
    assert sum(event.action == "Verwijderd" for event in events) == 18
    assert len({event.bwb_id for event in events}) == 14
    first = events[0]
    assert (first.bwb_id, first.label, first.action) == (
        "BWBR0053430",
        "2026-12-04_1",
        "Toegevoegd",
    )


def test_a_file_removed_then_added_again_counts_as_present(kit: "type[Kit]") -> None:
    actions = latest_actions(parse_event_file(kit.recorded("events-2026-12-11.xml")))
    # Treaty BWBV0001716's files were replaced: each Verwijderd is followed by a Toegevoegd.
    treaty = {label: action for (bwb_id, label), action in actions.items() if bwb_id[:4] == "BWBV"}
    assert len(treaty) == 19
    assert set(treaty.values()) == {"Toegevoegd"}


def test_events_are_ordered_by_time_not_by_position() -> None:
    body = (
        b'<?xml version="1.0" encoding="utf-8"?><events dag="2026-12-11">'
        b'<event itempath="BWBR1/2026-01-01_0/xml" itemname="x" '
        b'time_created="17:00:00.1234567+01:00" action="Verwijderd" />'
        b'<event itempath="BWBR1/2026-01-01_0/xml" itemname="x" '
        b'time_created="04:00:00.7654321+01:00" action="Toegevoegd" />'
        b"</events>"
    )
    assert latest_actions(parse_event_file(body)) == {("BWBR1", "2026-01-01_0"): "Verwijderd"}


def test_a_later_day_wins_over_an_earlier_one() -> None:
    day1 = parse_event_file(
        b'<events dag="2026-12-10"><event itempath="BWBR1/2026-01-01_0/xml" '
        b'time_created="23:00:00+01:00" action="Verwijderd" /></events>'
    )
    day2 = parse_event_file(
        b'<events dag="2026-12-11"><event itempath="BWBR1/2026-01-01_0/xml" '
        b'time_created="01:00:00+01:00" action="Toegevoegd" /></events>'
    )
    assert latest_actions([*day1, *day2]) == {("BWBR1", "2026-01-01_0"): "Toegevoegd"}


def test_a_broken_event_file_is_a_parse_error() -> None:
    with pytest.raises(ParseError, match="event file"):
        parse_event_file(b"<html><body>Storing</body></html>")
    with pytest.raises(ParseError, match="event file"):
        parse_event_file(b"not xml")


# --- SRU --------------------------------------------------------------------------------- #


def test_the_recorded_sru_page_reads_as_65_toestand_records(kit: "type[Kit]") -> None:
    page = parse_sru_page(kit.recorded("sru-modified-2026-12-11.xml"))
    assert (page.total, page.next_position) == (65, None)
    assert len(page.records) == 65
    assert len({record.bwb_id for record in page.records}) == 15
    closed = [r for r in page.records if r.bwb_id == "BWBR0051895"]
    assert [(r.label, r.valid_from, r.einddatum) for r in closed] == [
        ("2025-12-05_0", date(2025, 12, 5), "2026-12-04")
    ]


def test_an_sru_page_names_its_next_position(kit: "type[Kit]") -> None:
    body = kit.sru_response(
        [{"id": "BWBR1", "label": "2026-01-01_0", "start": "2026-01-01", "end": "9999-12-31"}],
        total=1001,
        next_position=1001,
    )
    page = parse_sru_page(body)
    assert (page.total, page.next_position, len(page.records)) == (1001, 1001, 1)


def test_an_sru_diagnostic_is_a_parse_error() -> None:
    body = (
        b'<searchRetrieveResponse xmlns="http://www.loc.gov/zing/srw/"><version>1.2</version>'
        b"<diagnostics><diagnostic><message>Query syntax error</message></diagnostic>"
        b"</diagnostics></searchRetrieveResponse>"
    )
    with pytest.raises(ParseError, match="Query syntax error"):
        parse_sru_page(body)


# --- manifests --------------------------------------------------------------------------- #


def test_a_manifest_lists_every_toestand_in_label_order(kit: "type[Kit]") -> None:
    manifest = parse_manifest(kit.recorded("manifest-BWBR0039792.xml"))
    assert manifest.bwb_id == "BWBR0039792"
    labels = [expression.label for expression in manifest.expressions]
    assert len(labels) == 44
    assert labels == sorted(labels, key=label_order)
    assert labels.index("2026-08-11_0") + 1 == labels.index("2026-08-11_1")
    latest = manifest.expressions[-1]
    assert (latest.label, latest.einddatum, latest.deleted) == ("2026-12-05_0", "9999-12-31", False)
    assert latest.sha512 is not None and len(latest.sha512) == 128
    assert latest.modified == datetime(2026, 12, 11, 16, 43, 17, tzinfo=UTC)


def test_label_order_sorts_sequence_numbers_as_numbers() -> None:
    labels = ["2026-01-01_10", "2026-01-01_2", "2025-12-31_0"]
    assert sorted(labels, key=label_order) == ["2025-12-31_0", "2026-01-01_2", "2026-01-01_10"]


def test_a_deleted_item_is_flagged(kit: "type[Kit]") -> None:
    body = kit.manifest_xml(
        "BWBR1",
        [
            {"label": "2026-01-01_0", "start": "2026-01-01", "end": "9999-12-31", "deleted": True},
        ],
    )
    [expression] = parse_manifest(body).expressions
    assert expression.deleted is True


def test_a_broken_manifest_is_a_parse_error() -> None:
    with pytest.raises(ParseError, match="manifest"):
        parse_manifest(b"<toestand/>")


def test_einddatum_is_inclusive_and_9999_is_open() -> None:
    assert valid_to_from_einddatum("2025-06-30") == date(2025, 7, 1)
    assert valid_to_from_einddatum("9999-12-31") is None
    with pytest.raises(ParseError, match="einddatum"):
        valid_to_from_einddatum("31-12-2025")

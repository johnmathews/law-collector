"""The ingestion feed reader (`feed.py`), on a recorded page of 2026-12-11.

W9 acceptance criterion 2: a recorded feed page with template text in `<id>` deduplicates
by `notifEntry:cellarId`, never by the Atom id (F22). The page is page 1 of the work-level
feed for 2026-12-11, trimmed to 43 entries for 14 works (each kept entry byte-identical):
one consolidation is notified 17 times, another 8 times.
"""

from datetime import UTC, datetime
from pathlib import Path

import pytest

from lawc.collectors.base import ParseError
from lawc.collectors.eu_cellar.feed import FeedEntry, latest_by_work, parse_feed_page

RECORDED = Path(__file__).resolve().parent / "recorded"
PAGE = (RECORDED / "feed-2026-12-11-p1.xml").read_bytes()
TWICE_NOTIFIED = "7218f8a8-f40c-11f1-a9c0-01aa75ed71a1"


def test_pin_the_recorded_page_has_template_text_in_its_atom_ids() -> None:
    assert b"<id>${item.cellarUri}_2026-12-11T00:00:33.240+01:00</id>" in PAGE
    assert b"<title>$item.title</title>" in PAGE
    assert b'<link href="$item.cellarUri"/>' in PAGE


def test_the_page_reads_entries_paging_and_types() -> None:
    page = parse_feed_page(PAGE)
    assert len(page.entries) == 43
    assert page.page == 1
    assert page.more is True
    first = page.entries[0]
    assert first.cellar_id == "81712fb8-f422-11f1-a9c0-01aa75ed71a1"
    assert first.updated == datetime(2026, 12, 10, 23, 0, 33, 240000, tzinfo=UTC)
    assert first.type == "update"
    assert first.classes == frozenset({"act_consolidated", "resource_legal", "work"})
    assert "consolidation:2023D2682%2F20261116_0010010" in first.identifiers


def test_entries_deduplicate_by_cellar_id_not_by_atom_id() -> None:
    """Criterion 2: 43 notifications, 14 works; the latest notification of each wins."""
    entries = parse_feed_page(PAGE).entries
    works = latest_by_work(entries)
    assert len(works) == 14
    notified = [entry for entry in entries if entry.cellar_id == TWICE_NOTIFIED]
    assert len(notified) == 17
    assert works[TWICE_NOTIFIED].updated == max(entry.updated for entry in notified)


def test_two_works_notified_in_the_same_millisecond_stay_two_works() -> None:
    """Their Atom ids are the same template text plus the same time: never merge them."""
    at = "2026-12-11T00:00:33.240+01:00"
    body = _page(
        _entry("aaaaaaaa-0000-0000-0000-000000000001", at),
        _entry("aaaaaaaa-0000-0000-0000-000000000002", at),
    )
    works = latest_by_work(parse_feed_page(body).entries)
    assert sorted(works) == [
        "aaaaaaaa-0000-0000-0000-000000000001",
        "aaaaaaaa-0000-0000-0000-000000000002",
    ]


def test_an_entry_without_a_cellar_id_is_refused() -> None:
    body = _page(_entry("x", "2026-12-11T00:00:33.240+01:00").replace("cellar:x", ""))
    with pytest.raises(ParseError, match="cellarId"):
        parse_feed_page(body)


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (b'{"head": {}}', "not well-formed"),
        (b"<html><body>challenge</body></html>", "not an Atom feed"),
        (b'<!DOCTYPE x [<!ENTITY a "b">]><feed/>', "ENTITY"),
        (b"<!DOCTYPE feed><feed/>", "DOCTYPE"),
    ],
)
def test_anything_but_a_feed_page_is_refused(body: bytes, message: str) -> None:
    with pytest.raises(ParseError, match=message):
        parse_feed_page(body)


def test_feed_entries_are_value_objects() -> None:
    entry = latest_by_work(parse_feed_page(PAGE).entries)[TWICE_NOTIFIED]
    assert isinstance(entry, FeedEntry)
    assert entry.is_delete is False


def _entry(cellar_id: str, updated: str, kind: str = "update") -> str:
    return (
        "<entry><title>$item.title</title><summary>$item.entrySummary</summary>"
        f"<id>${{item.cellarUri}}_{updated}</id><updated>{updated}</updated>"
        f"<notifEntry:cellarId>cellar:{cellar_id}</notifEntry:cellarId>"
        '<link href="$item.cellarUri"/>'
        f"<notifEntry:type>{kind}</notifEntry:type>"
        "<notifEntry:wemiClass>WORK</notifEntry:wemiClass><notifEntry:classes>"
        "<notifEntry:class>http://publications.europa.eu/ontology/cdm#resource_legal"
        "</notifEntry:class></notifEntry:classes></entry>"
    )


def _page(*entries: str) -> bytes:
    return (
        '<?xml version="1.0" encoding="UTF-8"?><feed '
        'xmlns:notifReq="http://publications.europa.eu/atom/notificationRequest" '
        'xmlns:notifEntry="http://publications.europa.eu/atom/notificationEntry" '
        'xmlns="http://www.w3.org/2005/Atom"><notifReq:page>1</notifReq:page>'
        "<notifReq:moreEntries>false</notifReq:moreEntries>" + "".join(entries) + "</feed>"
    ).encode()

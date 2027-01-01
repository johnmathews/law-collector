"""Pins on uk_govuk's `source.toml`. docs/sources/uk-govuk.md explains each value: a change here is
a decision, so change the document with it."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from croniter import croniter

import lawc.collectors.uk_govuk
from lawc.collectors.base import CollectorWithoutReader
from lawc.collectors.registry import RegisteredSource, Registry, load_source_package
from lawc.collectors.uk_govuk import collector


@pytest.fixture
def govuk() -> RegisteredSource:
    """As it is: the other tests have smaller numbers."""
    return load_source_package(Path(lawc.collectors.uk_govuk.__file__).parent)


def test_it_only_keeps_copies_and_is_not_switched_on(govuk: RegisteredSource) -> None:
    config = govuk.config
    assert (config.collect_only, config.read_copies, config.enabled) == (True, False, False)
    assert issubclass(govuk.collector_class, CollectorWithoutReader)
    assert govuk.key not in {source.key for source in Registry.discover().public()}
    assert config.jurisdiction == "GB"
    assert govuk.collector_class.emits_withdrawals is False
    assert [route.name for route in govuk.create().routes()] == ["api", "files"]


def test_the_types_and_the_fewest_documents_of_each(govuk: RegisteredSource) -> None:
    """95% of what the search named on 2027-01-01, in all 112,746. Fewer is a gap in the copy."""
    assert govuk.config.document_types == {
        "hmrc_manual": 240,
        "hmrc_manual_section": 81900,
        "statutory_guidance": 1540,
        "regulation": 860,
        "consultation": 0,
        "open_consultation": 10,
        "closed_consultation": 800,
        "consultation_outcome": 6130,
        "cma_case": 2470,
        "detailed_guide": 10130,
        "manual": 165,
        "manual_section": 2530,
        "html_publication": 2000,
    }
    assert govuk.config.about.types.keys() == govuk.config.document_types.keys()
    assert collector.ATTACHMENT in govuk.config.document_types


def test_the_types_whose_files_are_copied(govuk: RegisteredSource) -> None:
    """The owner asked for these on 2027-01-01: most of their documents are little but a file."""
    assert govuk.config.files_of == ("statutory_guidance", "regulation")


def test_nobody_left_a_document_out(govuk: RegisteredSource) -> None:
    assert govuk.config.leave_out == ()


SITE, FILES = "www.gov.uk", "assets.publishing.service.gov.uk"


@pytest.mark.parametrize("host", [SITE, FILES])
def test_each_host_at_600_a_minute_with_one_request_at_a_time(
    govuk: RegisteredSource, host: str
) -> None:
    """The site publishes that limit. The file server publishes none, and gets the same."""
    assert list(govuk.config.hosts) == [SITE, FILES]
    policy = govuk.config.hosts[host]
    assert (policy.start_per_minute, policy.ceiling, policy.max_concurrency) == (600, 600, 1)
    assert policy.bearer_setting is None


def test_what_each_host_is_asked_for(govuk: RegisteredSource) -> None:
    hosts = {name: urlsplit(url).hostname for name, url in govuk.config.endpoints.items()}
    assert hosts == {"search": SITE, "content": SITE, "files": FILES}
    assert govuk.config.hosts[SITE].accept == "application/json"
    # No web page: the fetch layer then refuses one (docs/fetch-layer.md section 4.2).
    accept = govuk.config.hosts[FILES].accept
    assert accept == "application/*, image/*, text/csv, text/plain"


def test_the_largest_file_fits_in_the_workers_memory(govuk: RegisteredSource) -> None:
    """The worker has 1 GB, and a run can need three times the file: docs/sources/uk-govuk.md §7."""
    assert govuk.config.hosts[FILES].max_body_bytes == 128 * 1024 * 1024


def test_how_the_list_is_read_and_when_a_copy_has_a_gap() -> None:
    """The search gives at most 1,500 documents a page. Each reading has other pages."""
    assert collector.PAGE_SIZES == (1500, 1490, 1480)
    assert (collector.OVERLAP, collector.MOST_BROKEN, collector.SLICES) == (50, 3, 30)
    assert (collector.MOST_NOT_THERE, collector.ONE_IN, collector.JUDGED_FROM) == (20, 50, 20)
    assert (collector.MOST_NOT_THERE_IN_ALL, collector.ALL_NOT_THERE) == (200, 5)
    assert (collector.MOST_WITHOUT_TEXT, collector.MOST_NOT_ASKED) == (20, 20)
    assert collector.MOST_FALLEN == 50
    assert collector.MOST_FAILED_FILES == 10


def test_it_runs_between_the_other_sources_and_the_fcas(govuk: RegisteredSource) -> None:
    def minute(source: RegisteredSource) -> int:
        """Of the day, in London, in which the schedules of Amsterdam are an hour earlier."""
        schedule = source.config.schedule
        at = croniter(schedule.cron, datetime(2027, 1, 4)).get_next(datetime)
        return at.hour * 60 + at.minute - 60 * (schedule.timezone == "Europe/Amsterdam")

    registry = Registry.discover()
    assert govuk.config.schedule.timezone == "Europe/London"
    own, fcas = minute(govuk), minute(registry.get("uk_fca_handbook"))
    assert own == 7 * 60 + 15  # 08:15 in Amsterdam, all year
    assert own < fcas
    others = [s for s in registry if s.config.schedule.timezone == "Europe/Amsterdam"]
    assert len(others) >= 3
    assert all(minute(each) <= own - 60 for each in others)


def test_a_first_copy_starts_before_there_was_a_gov_uk(govuk: RegisteredSource) -> None:
    """So it is whole without a `--since`, which somebody could forget."""
    schedule = govuk.config.schedule
    back = timedelta(days=schedule.initial_lookback_days)
    assert datetime.now(UTC) - back < datetime(2012, 1, 1, tzinfo=UTC)
    assert schedule.overlap_hours == 6


def test_the_source_is_named_as_the_licence_asks(govuk: RegisteredSource) -> None:
    licence = govuk.config.licence
    assert licence.name == "Open Government Licence v3.0"
    assert "Contains public sector information licensed under" in licence.attribution
    assert "GOV.UK" in licence.attribution

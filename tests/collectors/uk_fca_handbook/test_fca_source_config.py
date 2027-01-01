"""Pins on uk_fca_handbook's `source.toml`. docs/sources/uk-fca-handbook.md explains each value: a
change here is a decision, so change the document with it."""

from urllib.parse import urlsplit

from croniter import croniter

from lawc.collectors.base import CollectorWithoutReader
from lawc.collectors.registry import RegisteredSource, Registry
from lawc.collectors.uk_fca_handbook.collector import TREES
from lawc.config import PORTAL_KEYS

HOST = "api.handbook.fca.org.uk"
KEY_HOSTS = PORTAL_KEYS["uk_fca_handbook_api_key"]
"""Read at import, before a test's own list takes its place."""


def test_it_only_keeps_copies_and_clients_do_not_see_it(fca: RegisteredSource) -> None:
    config = fca.config
    assert (config.collect_only, config.read_copies, config.enabled) == (True, False, True)
    assert issubclass(fca.collector_class, CollectorWithoutReader)
    assert fca.key not in {source.key for source in Registry.discover().public()}
    assert config.jurisdiction == "GB"


def test_only_the_api_is_asked_at_its_limit_and_with_its_key(fca: RegisteredSource) -> None:
    """The terms forbid a program to read the FCA's websites (clause 35.3)."""
    assert list(fca.config.hosts) == [HOST]
    assert {urlsplit(url).hostname for url in fca.config.endpoints.values()} == {HOST}
    policy = fca.config.hosts[HOST]
    assert (policy.start_per_minute, policy.ceiling, policy.max_concurrency) == (60, 60, 1)
    assert policy.bearer_setting == "uk_fca_handbook_api_key"
    assert policy.retry.max_attempts == 3


def test_a_tree_may_lose_one_chapter_in_twenty(fca: RegisteredSource) -> None:
    """Of the 979 and 1,357 that they named on 2027-01-01. Fewer is a gap in the copy."""
    assert [(tree.endpoint, tree.fewest) for tree in TREES] == [
        ("handbook_tree", 930),
        ("standards_tree", 1290),
    ]


def test_it_never_says_that_a_document_is_withdrawn(fca: RegisteredSource) -> None:
    """A tree marks what is deleted, and nobody has read yet what that means."""
    assert fca.collector_class.emits_withdrawals is False


def test_the_key_goes_to_the_api_alone() -> None:
    assert frozenset({HOST}) == KEY_HOSTS


def test_it_runs_after_the_other_sources(fca: RegisteredSource) -> None:
    schedule = fca.config.schedule
    assert schedule.timezone == "Europe/London"
    assert croniter.is_valid(schedule.cron)
    assert schedule.cron == "30 8 * * *"  # 09:30 in Amsterdam, all year


def test_the_source_is_named_as_the_terms_ask(fca: RegisteredSource) -> None:
    licence = fca.config.licence
    assert licence.name == "Open Government Licence v3.0"
    assert "Financial Conduct Authority" in licence.attribution
    assert "© FCA" in licence.attribution

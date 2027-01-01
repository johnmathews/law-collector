"""Pins on uk_fca_handbook's `source.toml`. docs/sources/uk-fca-handbook.md explains each value: a
change here is a decision, so change the document with it."""

from urllib.parse import urlsplit

from croniter import croniter

from lawc.collectors.base import CollectorWithoutReader
from lawc.collectors.registry import RegisteredSource, Registry
from lawc.config import PORTAL_KEYS

HOST = "api.handbook.fca.org.uk"
KEY_HOSTS = PORTAL_KEYS["uk_fca_handbook_api_key"]
"""Read at import, before a test's own list takes its place."""


def test_it_only_keeps_copies_and_is_not_switched_on(fca: RegisteredSource) -> None:
    config = fca.config
    assert (config.collect_only, config.read_copies, config.enabled) == (True, False, False)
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

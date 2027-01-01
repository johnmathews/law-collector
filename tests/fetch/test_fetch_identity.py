"""Who every request to a portal says it is from (docs/fetch-layer.md §2.3)."""

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

import pytest

from lawc import __version__
from lawc.config import Settings
from lawc.fetch import PROJECT_URL, HostPolicy, user_agent

if TYPE_CHECKING:
    from tests.fetch.conftest import Portals

HOST = "api.example.test"


def settings(contact: str) -> Settings:
    return Settings(_env_file=None, fetch_contact=contact)


@pytest.mark.parametrize(
    "contact",
    [
        "crawler@example.org",
        "first.last+law@sub.example.org",
        "https://example.org/contact?about=crawler",
        "mailto:crawler@example.org",
    ],
)
async def test_every_request_names_the_product_its_site_and_the_contact(
    portals: "Portals", policy: Callable[..., HostPolicy], contact: str
) -> None:
    async with portals.fetcher({HOST: policy()}, settings(f" {contact}\n")) as fetcher:
        await fetcher.fetch(f"https://{HOST}/a")
        await fetcher.post_json(f"https://{HOST}/a", {})
    expected = f"Constanto/{__version__} (+https://constanto.eu; {contact})"
    assert portals.sent("user-agent") == [expected, expected]


def test_without_a_contact_it_is_the_projects_page(caplog: pytest.LogCaptureFixture) -> None:
    shown = user_agent(settings(""))
    assert shown == f"Constanto/{__version__} (+https://constanto.eu; {PROJECT_URL})"
    assert PROJECT_URL == "https://github.com/johnmathews/law-collector"
    assert caplog.records == []


@pytest.mark.parametrize(
    "contact",
    [
        "crawler@example.org\r\nX-Injected: 1",
        "crawler@example.org) Mozilla/5.0 (x",
        "crawler@example.org; more",
        "crawlér@example.org",
        "crawler\\@example.org",
        "ask the crawler",
        "crawler",
        "https://",
        "a" * 250 + "@example.org",
    ],
)
async def test_a_bad_contact_falls_back_with_a_warning_and_the_work_goes_on(
    portals: "Portals",
    policy: Callable[..., HostPolicy],
    caplog: pytest.LogCaptureFixture,
    contact: str,
) -> None:
    caplog.set_level(logging.WARNING)
    async with portals.fetcher({HOST: policy()}, settings(contact)) as fetcher:
        assert (await fetcher.fetch(f"https://{HOST}/a")).ok
    assert portals.sent("user-agent") == [user_agent(settings(""))]
    [record] = caplog.records
    assert "LAWC_FETCH_CONTACT" in record.getMessage()
    assert contact not in record.getMessage().replace(PROJECT_URL, "")


async def test_without_settings_of_its_own_a_fetcher_reads_the_process_s(
    portals: "Portals", policy: Callable[..., HostPolicy], monkeypatch: pytest.MonkeyPatch
) -> None:
    """So no place that builds one can forget the contact."""
    monkeypatch.setenv("LAWC_FETCH_CONTACT", "crawler@example.org")
    async with portals.fetcher({HOST: policy()}) as fetcher:
        await fetcher.fetch(f"https://{HOST}/a")
    [sent] = portals.sent("user-agent")
    assert sent is not None and sent.endswith("; crawler@example.org)")

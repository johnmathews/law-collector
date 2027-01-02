"""The name and the time zone of a country come from its sources: no change to shared code."""

from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from lawc.api.routes.works import today_in
from lawc.collectors.countries import Country, countries
from lawc.collectors.registry import RegisteredSource, Registry

LATE = datetime(2027, 6, 30, 23, 30, tzinfo=UTC)


@pytest.fixture
def croatian(tmp_path: Path, toy_copy: Callable[[], RegisteredSource]) -> RegisteredSource:
    path = tmp_path / "toy_source" / "source.toml"
    text = path.read_text(encoding="utf-8")
    for old, new in {'"XX"': '"HR"', '"Nowhere"': '"Croatia"', "/Amsterdam": "/Zagreb"}.items():
        assert old in text
        text = text.replace(old, new)
    path.write_text(text, encoding="utf-8")
    return toy_copy()


@pytest.fixture
def registered(croatian: RegisteredSource, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(Registry, "discover", lambda: Registry([croatian]))
    countries.cache_clear()
    yield
    countries.cache_clear()


def test_a_source_brings_the_name_and_the_zone_of_its_country(registered: None) -> None:
    assert countries()["HR"] == Country("Croatia", "Europe/Zagreb")
    assert today_in("HR", LATE) == date(2027, 7, 1)
    assert today_in("UK", LATE) == date(2027, 6, 30), "no source can have this code"


def test_a_source_does_not_change_a_country_that_we_know() -> None:
    """The EU's source runs on Amsterdam's clock, and the EU's own zone stays Brussels."""
    assert countries()["EU"] == Country("European Union", "Europe/Brussels")
    assert today_in("GB", LATE) == date(2027, 7, 1)

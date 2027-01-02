"""The name and the time zone of a country, by its code.

A law starts at midnight in its own country, so the API needs the zone to know which version
is in force today. The first countries are in the tables here. Any other comes from the settings
of its sources (`[about].country` and `[schedule].timezone`), so a new country needs no change
here. The contract suite refuses a code that is no country (`contract_marks.check_country`).
"""

from collections.abc import Iterable
from dataclasses import dataclass
from functools import cache

from lawc.collectors.registry import RegisteredSource, Registry


@dataclass(frozen=True, slots=True)
class Country:
    name: str
    timezone: str


KNOWN = {
    "NL": Country("Netherlands", "Europe/Amsterdam"),
    "EU": Country("European Union", "Europe/Brussels"),
    "DE": Country("Germany", "Europe/Berlin"),
    "GB": Country("United Kingdom", "Europe/London"),
}


def countries_of(sources: Iterable[RegisteredSource]) -> dict[str, Country]:
    """`KNOWN`, and the countries that only these sources name."""
    found = {
        source.config.jurisdiction: Country(
            source.config.about.country, source.config.schedule.timezone
        )
        for source in sources
    }
    return found | KNOWN


@cache
def countries() -> dict[str, Country]:
    """Every country that a registered source covers, and `KNOWN`."""
    return countries_of(Registry.discover())

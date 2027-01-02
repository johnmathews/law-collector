"""Pins on nl_bwb's `source.toml`: it is enabled, with its schedule and hold settings.

These pin values, not behaviour; docs/sources/nl-bwb.md §4.2 and §7 explain each one. A
change here is a decision: update the doc with it.
"""

from pathlib import Path

import lawc.collectors.nl_bwb
from lawc.collectors.registry import RegisteredSource, Registry, load_source_package


def _nl_bwb() -> RegisteredSource:
    return load_source_package(Path(lawc.collectors.nl_bwb.__file__).parent)


def test_pin_enabled_after_the_backfill() -> None:
    assert _nl_bwb().config.enabled is True


def test_pin_the_enabled_sources() -> None:
    # nl_op was switched on by W44 (nl-op.md section 4.1), eu_cellar by W74 (eu-cellar.md
    # section 4.6), each after its backfill. uk_fca_handbook only keeps copies (W5).
    enabled = sorted(source.key for source in Registry.discover().enabled())
    assert enabled == ["eu_cellar", "nl_bwb", "nl_op", "uk_fca_handbook"]


def test_pin_daily_schedule_and_first_run_lookback() -> None:
    schedule = _nl_bwb().config.schedule
    assert (schedule.cron, schedule.timezone) == ("30 6 * * *", "Europe/Amsterdam")
    assert schedule.overlap_hours == 48
    assert schedule.initial_lookback_days == 2


def test_pin_hold_settings() -> None:
    health = _nl_bwb().config.health
    assert (health.volume_min, health.volume_max) == (0, 5000)
    assert health.change_threshold == 0.1

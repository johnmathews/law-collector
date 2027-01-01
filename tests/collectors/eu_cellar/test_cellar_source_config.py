"""Pins on eu_cellar's `source.toml`: it is enabled, with its schedule and health settings.

These pin values, not behaviour; docs/sources/eu-cellar.md §4.6 and §7 explain each one. A
change here is a decision: update the doc with it. The hosts and the rate are pinned in
`test_cellar_hosts.py`, the look-back in `test_cellar_look_back.py`.
"""

from lawc.collectors.registry import RegisteredSource


def test_pin_enabled_after_the_backfill(eu_cellar: RegisteredSource) -> None:
    assert eu_cellar.config.enabled is True


def test_pin_daily_schedule_and_first_run_lookback(eu_cellar: RegisteredSource) -> None:
    schedule = eu_cellar.config.schedule
    assert (schedule.cron, schedule.timezone) == ("15 7 * * *", "Europe/Amsterdam")
    assert schedule.overlap_hours == 48
    assert schedule.initial_lookback_days == 2


def test_pin_health_settings(eu_cellar: RegisteredSource) -> None:
    health = eu_cellar.config.health
    assert (health.volume_min, health.volume_max) == (0, 5000)
    assert health.change_threshold == 0.02
    assert set(health.required_fields) == {
        "work.type",
        "expression.title",
        "provisions",
        "provisions.text",
    }

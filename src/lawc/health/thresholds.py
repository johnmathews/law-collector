"""The thresholds of the health checks, from the `LAWC_HEALTH_*` settings (docs/health.md §5)."""

from dataclasses import dataclass
from typing import Self

from lawc.config import Settings, get_settings


@dataclass(frozen=True, slots=True)
class HealthThresholds:
    """When a check fails. The defaults equal the settings' defaults (a test checks).

    - `baseline_days`: how far back the volume baseline looks.
    - `baseline_min_runs`: same-weekday runs needed before the baseline replaces the
      `source.toml` band.
    - `volume_z`: from this robust score on, a verdict's reason calls the day busy.
    - `known_again_due_min`, `known_again_ratio_min`: a run is short when at least so many
      documents of earlier runs are due in it and less than this share comes back.
    - `start_days_max`: after lists were short on so many days, a short run that read
      documents moves the start.
    - `null_rate_max`, `parse_failure_rate_max`, `fetch_failure_rate_max`: the highest
      rates that still pass (a rate equal to the limit passes).
    """

    baseline_days: int = 28
    baseline_min_runs: int = 3
    volume_z: float = 3.5
    known_again_due_min: int = 20
    known_again_ratio_min: float = 0.8
    start_days_max: int = 7
    null_rate_max: float = 0.2
    parse_failure_rate_max: float = 0.05
    fetch_failure_rate_max: float = 0.2

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> Self:
        """The thresholds the settings configure (default: the process's settings)."""
        settings = settings or get_settings()
        return cls(
            baseline_days=settings.health_baseline_days,
            baseline_min_runs=settings.health_baseline_min_runs,
            volume_z=settings.health_volume_z,
            known_again_due_min=settings.health_known_again_due_min,
            known_again_ratio_min=settings.health_known_again_ratio_min,
            start_days_max=settings.health_start_days_max,
            null_rate_max=settings.health_null_rate_max,
            parse_failure_rate_max=settings.health_parse_failure_rate_max,
            fetch_failure_rate_max=settings.health_fetch_failure_rate_max,
        )

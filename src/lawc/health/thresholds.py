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
    - `volume_min_ratio`, `volume_z`: a volume quarantines when it is below
      `volume_min_ratio` of the median and its robust score is at or below `-volume_z`.
    - `null_rate_max`, `parse_failure_rate_max`, `fetch_failure_rate_max`: the highest
      rates that still pass (a rate equal to the limit passes).
    """

    baseline_days: int = 28
    baseline_min_runs: int = 3
    volume_min_ratio: float = 0.6
    volume_z: float = 3.5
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
            volume_min_ratio=settings.health_volume_min_ratio,
            volume_z=settings.health_volume_z,
            null_rate_max=settings.health_null_rate_max,
            parse_failure_rate_max=settings.health_parse_failure_rate_max,
            fetch_failure_rate_max=settings.health_fetch_failure_rate_max,
        )

"""Health checks (W10): signals, verdicts, triage, metrics. docs/health.md describes them.

- `signals`: what is measured about a run, and the volume's robust score;
- `baseline`: earlier comparable runs, read from Postgres;
- `checks`: the checks and the order of the rules (`assess`), composed with W6's, and
  those that can reject a run before it is applied (`screen`);
- `triage`: the actions a judged run calls for;
- `metrics`: the `lawc_health_*` metrics, and `restore_last_good` and `restore_verdicts`
  for a restarted worker;
- `evaluator`: `HealthEvaluator`, the pipeline's default verdict provider, and
  `record_judged`/`record_released`, which the pipeline calls once a verdict is stored.
"""

from lawc.health.baseline import load_baseline
from lawc.health.checks import Assessment, Check, Finding, assess, screen
from lawc.health.evaluator import HealthEvaluator, TriageHook, record_judged, record_released
from lawc.health.metrics import (
    HEALTH_METRICS,
    HealthMetrics,
    Judgement,
    last_good_runs,
    latest_verdicts,
    restore_last_good,
    restore_verdicts,
)
from lawc.health.signals import Baseline, FieldRate, Signals, VolumeBasis, VolumeSignal, measure
from lawc.health.thresholds import HealthThresholds
from lawc.health.triage import Action, TriageDecision, triage

__all__ = [
    "HEALTH_METRICS",
    "Action",
    "Assessment",
    "Baseline",
    "Check",
    "FieldRate",
    "Finding",
    "HealthEvaluator",
    "HealthMetrics",
    "HealthThresholds",
    "Judgement",
    "Signals",
    "TriageDecision",
    "TriageHook",
    "VolumeBasis",
    "VolumeSignal",
    "assess",
    "last_good_runs",
    "latest_verdicts",
    "load_baseline",
    "measure",
    "record_judged",
    "record_released",
    "restore_last_good",
    "restore_verdicts",
    "screen",
    "triage",
]

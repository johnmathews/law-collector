"""What the evidence of a failing run shows, and so what a repair can prove (W81).

A run that could not read its files leaves those files behind. A fixture made from one of them
proves a repair, since the replay needs no network. A run that stopped on 404s, or before its
list was complete, leaves no such file: the task says what is known in our own counts, and a
patch for it is never called proven (docs/repair-agent.md §9).

No text of a portal gets into the task from here, only numbers and our own words.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from lawc.collectors.base import REQUIRED_FIELD_PATHS
from lawc.healer.incidents import IncidentRecord
from lawc.health.causes import failed_checks
from lawc.health.checks import Check
from lawc.health.signals import FETCH_STAGES, PERSISTENT_OUTCOMES
from lawc.runs.failures import WEB_PAGE

FILE_CHECKS = frozenset({Check.PARSE_FAILURES, Check.SCHEMA_DRIFT, Check.NULL_RATE})
"""The checks that a file of the run fails, so that a file shows the fault."""

_COUNTED = (
    (WEB_PAGE, "{} times a web page came in place of the document"),
    ("hash_mismatch", "{} files were not the ones that the source declared (their size or hash)"),
    ("host_not_allowed", "{} addresses are on a host that source.toml does not list"),
)


@dataclass(frozen=True)
class Fault:
    """`files`: the sha256 of each failing file that shows the fault, so that a fixture made from
    one can prove a repair. Without any, `what` says in sentences what is known.

    A file that was read shows a fault too, when the run stopped on one of the undeclared schema
    `versions`, or on required fields that were `blank` too often."""

    files: frozenset[str] = frozenset()
    what: str = ""
    versions: tuple[str, ...] = ()
    blank: tuple[str, ...] = ()

    @property
    def in_files(self) -> bool:
        return bool(self.files)


def fault_of(
    incident: IncidentRecord, manifest: Mapping[str, Any], run: Mapping[str, Any]
) -> Fault:
    """Read it from the bundle: `manifest` is its `incident.json`, `run` its `run.json`."""
    checks = checks_of_latest(incident, run)
    failing = frozenset(
        str(entry["sha256"])
        for entry in manifest["evidence"]
        if entry.get("role") == "failing" and "path" in entry
    )
    if failing and (not checks or FILE_CHECKS.intersection(checks)):
        versions, blank = faults_of_read_files(run.get("verdict_reason"), run.get("stats"))
        return Fault(failing, versions=versions, blank=blank)
    known = [*_completion(checks), *_downloads(run)]
    if failing:
        known.append(
            "The files in /bundle/evidence/failing/ could not be read either, but they are "
            "another, smaller fault: it did not stop the run"
        )
    known = known or ["No file of the run shows what went wrong"]
    return Fault(what=". ".join(known) + ".")


def faults_of_read_files(reason: str | None, stats: Any) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """What stopped a run although its files were read: the undeclared schema versions, and the
    required fields that were blank too often."""
    checks, stats = checks_named(reason), _mapping(stats)
    versions = _mapping(_mapping(stats.get("schema_drift")).get("undeclared"))
    fields = _mapping(stats.get("required_fields"))
    return (
        tuple(versions) if Check.SCHEMA_DRIFT in checks else (),
        tuple(
            path
            for path in fields
            if Check.NULL_RATE in checks
            and path in REQUIRED_FIELD_PATHS
            and f"{path} is blank in " in (reason or "")
        ),
    )


def checks_named(reason: str | None) -> tuple[str, ...]:
    """`failed_checks`, where a run that ended early has that check alone: its reason quotes the
    run's error, whose text can come from a portal and can imitate our other sentences."""
    named = failed_checks(reason)
    return (Check.COMPLETION.value,) if Check.COMPLETION in named else named


def checks_of_latest(incident: IncidentRecord, run: Mapping[str, Any]) -> tuple[str, ...]:
    """The checks that the incident's latest failing run failed; none when they are unknown."""
    if run.get("id") == incident.last_run_id:
        named = checks_named(run.get("verdict_reason"))
        if named:
            return named
    return incident.checks if incident.last_run_id == incident.run_id else ()


def _completion(checks: tuple[str, ...]) -> list[str]:
    if Check.COMPLETION not in checks:
        return []
    return [
        "The run ended before its list was complete, so documents can be missing from it. How it "
        "ended is `error` in /bundle/evidence/run.json"
    ]


def _downloads(run: Mapping[str, Any]) -> list[str]:
    stats = _mapping(run.get("stats"))
    failures, outcomes = _mapping(stats.get("failures")), _mapping(stats.get("fetch_outcomes"))
    lost = sum(_count(failures.get(stage)) for stage in FETCH_STAGES)
    aside = _mapping(stats.get("outcomes_set_aside"))  # a document without this format
    gone = sum(_count(outcomes.get(n)) - _count(aside.get(n)) for n in PERSISTENT_OUTCOMES)
    fetched = _count(_mapping(run.get("counts")).get("fetched"))
    known = [f"{lost} of {fetched + lost} documents could not be fetched"] if lost else []
    if gone > 0:
        known.append(f"{gone} requests were answered with HTTP 404 or 410 (not found)")
    known += [text.format(n) for stage, text in _COUNTED if (n := _count(failures.get(stage)))]
    return known


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0

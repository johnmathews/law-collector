"""What the evidence of a failing run shows, and so what a repair can prove (W81).

A run that could not read its files leaves those files behind. A fixture made from one of them
proves a repair, since the replay needs no network. A run that stopped on 404s, or before its
list was complete, leaves no such file: the task says what is known in our own counts, and a
patch for it is never called proven (docs/repair-agent.md §9).

A fixture proves that a file can be read again, and not that a mark in it was decided about in the
right way. So a patch that decides about one says so first (`lawc.healer.driver`).

No text of a portal gets into the task from here, only numbers and our own words.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from lawc.collectors.base import REQUIRED_FIELD_PATHS
from lawc.healer.incidents import IncidentRecord
from lawc.health.causes import failed_checks
from lawc.health.checks import Check
from lawc.health.signals import (
    FETCH_STAGES,
    INTEGRITY_STAGES,
    PERSISTENT_OUTCOMES,
    TRANSIENT_OUTCOMES,
)
from lawc.runs.failures import PARSE_STAGES, WEB_PAGE

FILE_CHECKS = frozenset({Check.PARSE_FAILURES, Check.SCHEMA_DRIFT, Check.NULL_RATE})
"""The checks that a file of the run fails, so that a file shows the fault."""


_KINDS = (
    (
        "not_found",
        "{} request was answered with HTTP 404, 406 or 410 (not found)",
        "{} requests were answered with HTTP 404, 406 or 410 (not found)",
    ),
    (
        "no_answer",
        "{} request got no usable answer (network error, time-out, 429, 5xx or another error)",
        "{} requests got no usable answer (network error, time-out, 429, 5xx or another error)",
    ),
    (
        "refused",
        "{} request was refused (such as HTTP 403 or a bot check)",
        "{} requests were refused (such as HTTP 403 or a bot check)",
    ),
    (
        "empty",
        "{} request was answered with an empty page (HTTP 204)",
        "{} requests were answered with an empty page (HTTP 204)",
    ),
    (
        WEB_PAGE,
        "A web page came in place of {} document",
        "A web page came in place of {} documents",
    ),
    (
        "hash_mismatch",
        "{} file was not what the source declared (its size or hash)",
        "{} files were not what the source declared (their size or hash)",
    ),
    (
        "host_not_allowed",
        "{} address is on a host that source.toml does not list",
        "{} addresses are on a host that source.toml does not list",
    ),
)
"""How a download can fail: the kind, then what the task says of one and of more."""


@dataclass(frozen=True)
class Fault:
    """What stopped the run. `files`: the sha256 of each failing file that shows some of it, so
    that a fixture made from one can prove a repair: files that were `unreadable`, undeclared
    schema `versions`, and required fields that were `blank` too often. `what` says in
    sentences what no file shows, and a repair of that is never proven."""

    files: frozenset[str] = frozenset()
    what: str = ""
    unreadable: bool = False
    unread: Mapping[str, str] = field(default_factory=dict)
    """Those of `files` that failed to parse in the run, with the reason that it recorded. The
    old code can fail on any file for a fixture's own wrong `.meta.json`: that proves nothing."""
    versions: tuple[str, ...] = ()
    blank: tuple[str, ...] = ()
    lost: bool = False
    """Files show it, and none of them could be loaded into the bundle."""
    names: Mapping[str, str] = field(default_factory=dict)
    """The native id of each of `files`, where the run knew it."""

    @property
    def in_files(self) -> bool:
        return bool(self.files)


def fault_of(
    incident: IncidentRecord, manifest: Mapping[str, Any], run: Mapping[str, Any]
) -> Fault:
    """Read it from the bundle: `manifest` is its `incident.json`, `run` its `run.json`."""
    checks = checks_of_latest(incident, run)
    entries = {
        str(entry["sha256"]): entry
        for entry in manifest["evidence"]
        if entry.get("role") == "failing" and "path" in entry
    }
    failing = frozenset(entries)
    versions, blank = faults_of_read_files(run.get("verdict_reason"), run.get("stats"))
    unreadable = Check.PARSE_FAILURES in checks or not checks
    if failing and (not checks or FILE_CHECKS.intersection(checks)):
        shown = {
            Check.PARSE_FAILURES: unreadable,
            Check.SCHEMA_DRIFT: bool(versions),
            Check.NULL_RATE: bool(blank),
        }
        rest = [check for check in checks if not shown.get(Check(check))]
        return Fault(
            failing,
            _sentences(_stopped(rest, run)),
            unreadable,
            {
                sha: str(entry.get("reason"))
                for sha, entry in entries.items()
                if entry.get("failed_at") in PARSE_STAGES
            },
            versions,
            blank,
            names={sha: str(e["native_id"]) for sha, e in entries.items() if e.get("native_id")},
        )
    known = _stopped(checks, run)
    lost = bool(FILE_CHECKS.intersection(checks))
    if lost:
        known.append(
            "The files that show it could not be loaded into the bundle: they are no longer "
            "stored, or too large"
        )
    if failing:
        known.append(
            "The files in /bundle/evidence/failing/ could not be read either, but they are "
            "another, smaller fault: it did not stop the run"
        )
    beside = [] if Check.FETCH_FAILURES in checks else _downloads(run)
    if beside and known:
        # The row does not say which request ended a run early: it can be one of these.
        ended = {Check.COMPLETION, Check.BLOCKED}.intersection(checks)
        lead = "Its requests: " if ended else "Smaller, and it did not stop the run: "
        known.append(lead + "; ".join(beside))
    what = _sentences(known or beside or ["No file of the run shows what went wrong"])
    return Fault(what=what, lost=lost, unreadable=lost and Check.PARSE_FAILURES in checks)


def _sentences(known: list[str]) -> str:
    return " ".join(f"{sentence}." for sentence in known)


def faults_of_read_files(reason: str | None, stats: Any) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """What stopped a run although its files were read: the undeclared schema versions, and the
    required fields that were blank too often."""
    checks, stats = checks_named(reason, stats), _mapping(stats)
    text, fields = _our_words(reason, stats), _mapping(stats.get("required_fields"))
    return (
        tuple(_undeclared(stats)) if Check.SCHEMA_DRIFT in checks else (),
        tuple(
            path
            for path in fields
            if Check.NULL_RATE in checks
            and path in REQUIRED_FIELD_PATHS
            and f"{path} is blank in " in text
        ),
    )


def checks_named(reason: str | None, stats: Any) -> tuple[str, ...]:
    """`failed_checks`, where a run that ended early has that check alone: its reason quotes the
    run's error, whose text can come from a portal and can imitate our other sentences."""
    named = failed_checks(_our_words(reason, stats))
    return (Check.COMPLETION.value,) if Check.COMPLETION in named else named


def _our_words(reason: str | None, stats: Any) -> str:
    """The reason without the schema versions that it quotes, which are a portal's text too.
    The longest goes first: it can hold the text of another."""
    text = reason or ""
    quoted = [f"{name} ({count})" for name, count in _undeclared(stats).items()]
    for version in sorted(quoted, key=len, reverse=True):
        text = text.replace(version, "")
    return text


def _undeclared(stats: Any) -> Mapping[str, Any]:
    return _mapping(_mapping(_mapping(stats).get("schema_drift")).get("undeclared"))


def checks_of_latest(incident: IncidentRecord, run: Mapping[str, Any]) -> tuple[str, ...]:
    """The checks that the incident's latest failing run failed; none when they are unknown."""
    if run.get("id") == incident.last_run_id:
        named = checks_named(run.get("verdict_reason"), run.get("stats"))
        if named:
            return named
    return incident.checks if incident.last_run_id == incident.run_id else ()


def _stopped(checks: Iterable[str], run: Mapping[str, Any]) -> list[str]:
    """What stopped the run, check by check, in our own counts and words."""
    stats = _mapping(run.get("stats"))
    failures, fetched = _mapping(stats.get("failures")), _fetched(run)
    lost = sum(_count(failures.get(stage)) for stage in PARSE_STAGES)
    blank = faults_of_read_files(run.get("verdict_reason"), stats)[1]
    said: dict[str, list[str]] = {
        Check.COMPLETION: [
            "The run ended before its list was complete, so documents can be missing from it. "
            "How it ended is `error` in /bundle/evidence/run.json"
        ],
        Check.PARSE_FAILURES: [
            f"{lost} of {_many(fetched, 'file')} could not be read"
            if lost
            else "Files could not be read"
        ],
        Check.SCHEMA_DRIFT: ["Files have schema versions that source.toml does not list"],
        Check.NULL_RATE: ["Required fields were blank too often: " + ", ".join(blank)]
        if blank
        else ["Required fields were blank too often"],
        Check.FETCH_FAILURES: _downloads(run) or ["Documents could not be fetched"],
    }
    return [sentence for check in checks for sentence in said.get(check, [f"Check: {check}"])]


def _downloads(run: Mapping[str, Any]) -> list[str]:
    """The failed downloads, each kind with its count."""
    stats = _mapping(run.get("stats"))
    failures, outcomes = _mapping(stats.get("failures")), _mapping(stats.get("fetch_outcomes"))
    aside = _mapping(stats.get("outcomes_set_aside"))  # a document without this format

    def ended(*names: str) -> int:
        return sum(_count(outcomes.get(name)) - _count(aside.get(name)) for name in names)

    lost = sum(_count(failures.get(stage)) for stage in FETCH_STAGES)
    no_format = _count(stats.get("not_acceptable"))  # HTTP 406: an `error` in the outcomes
    counted = {
        "not_found": ended(*PERSISTENT_OUTCOMES) + no_format,
        "no_answer": ended(*TRANSIENT_OUTCOMES) - no_format,
        "refused": ended("blocked"),
        "empty": ended("no_content"),
        **{stage: _count(failures.get(stage)) for stage in (WEB_PAGE, *INTEGRITY_STAGES)},
    }
    total = _many(_fetched(run) + lost, "document")
    return ([f"{lost} of {total} could not be fetched"] if lost else []) + [
        (one if counted[kind] == 1 else more).format(counted[kind])
        for kind, one, more in _KINDS
        if counted[kind] > 0
    ]


def _many(count: int, noun: str) -> str:
    return f"{count} {noun}" if count == 1 else f"{count} {noun}s"


def _fetched(run: Mapping[str, Any]) -> int:
    return _count(_mapping(run.get("counts")).get("fetched"))


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0

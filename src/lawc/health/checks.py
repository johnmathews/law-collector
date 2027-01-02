"""The checks, and the order in which they decide a run's verdict (docs/health.md §3).

`assess` is pure: given a run, its change summary, a baseline and the limits, it composes
six rules with W6's `first_verdict`, and the first that objects decides:

1. `blocked`: a portal refused a request (`lawc.fetch.classify.REFUSED_BY`) -> `blocked`;
2. W6's `completion_rule`: the run did not succeed -> `quarantined`;
3. the health checks (schema drift, parse failures, null rates, fetch failures, low
   volume), as one rule -> `quarantined`, naming every check that failed;
4. `first_batch` (W8): the run would make more documents of a new source public than its first
   batch may have (`lawc.pipeline.batch`) -> `held`. Its reason also has those of rules 5 and 6;
5. `unverified` (W34): too many fetched documents kept as `unverified` (a stale declared
   size and hash) -> `held`;
6. W6's `hold_rule`: too much of the collection changed -> `held`.

Otherwise the run is `publishable`. Rules 1 to 3 need no change summary: `screen` decides
with them alone, before the run is applied, and gives the verdict `assess` would. W6's
rules are called, never re-implemented, so a run without unverified documents is `held`
exactly when `hold_rule` says so and no earlier rule objects.
"""

import calendar
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Self

from lawc.config import Settings, get_settings
from lawc.db.models import RunKind, RunVerdict
from lawc.fetch.classify import REFUSED_BY
from lawc.health.known_again import described, marks
from lawc.health.signals import Baseline, Signals, VolumeBasis, VolumeSignal, measure
from lawc.health.thresholds import HealthThresholds
from lawc.pipeline.verdicts import (
    RunReview,
    RunScreening,
    ScreeningRule,
    Verdict,
    VerdictRule,
    completion_rule,
    first_batch_rule,
    first_verdict,
    hold_rule,
)

NOT_PUBLISHED = "nothing is published and the raw data stays staged"


class Check(StrEnum):
    """One check. The values label `lawc_health_quarantines_total`."""

    BLOCKED = "blocked"
    COMPLETION = "completion"
    SCHEMA_DRIFT = "schema_drift"
    PARSE_FAILURES = "parse_failures"
    NULL_RATE = "null_rate"
    FETCH_FAILURES = "fetch_failures"
    VOLUME = "volume"
    FIRST_BATCH = "first_batch"
    UNVERIFIED = "unverified"
    HOLD = "hold"


@dataclass(frozen=True, slots=True)
class UnverifiedLimits:
    """The highest share of fetched documents that may be `unverified` before a run is
    held: `daily` for scheduled and manual runs (`LAWC_HEALTH_UNVERIFIED_RATE_MAX`),
    `backfill` for backfills (`LAWC_HEALTH_UNVERIFIED_RATE_MAX_BACKFILL`). A share equal
    to the limit passes. The defaults equal the settings' defaults (a test checks).
    """

    daily: float = 0.05
    backfill: float = 0.05

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> Self:
        """The limits the settings configure (default: the process's settings)."""
        settings = settings or get_settings()
        return cls(
            daily=settings.health_unverified_rate_max,
            backfill=settings.health_unverified_rate_max_backfill,
        )

    def for_kind(self, kind: RunKind) -> float:
        """The limit for a run of this kind."""
        return self.backfill if kind is RunKind.BACKFILL else self.daily


@dataclass(frozen=True, slots=True)
class Finding:
    """A check that failed: the verdict it calls for, why, and whether it looks passing."""

    check: Check
    verdict: RunVerdict
    reason: str
    transient: bool = False


@dataclass(frozen=True, slots=True)
class Assessment:
    """The verdict on a run, its signals, and every check that failed.

    `findings` lists all failed checks in rule order, including those of rules after the
    deciding one (a failed run's blank fields, say), but not of rules 4 to 6 for a run
    rejected by `screen`, which does not reach them. `causes` are the deciding rule's
    own findings: what triage and the quarantine counter act on.
    """

    verdict: Verdict
    signals: Signals
    findings: tuple[Finding, ...]
    causes: tuple[Finding, ...]
    weekday: int | None = None
    """The run's, in the source's timezone (0 is Monday)."""


# --- the health checks -------------------------------------------------------------- #


def _blocked(signals: Signals) -> list[Finding]:
    count = signals.blocked
    if not count:
        return []
    requests = "request" if count == 1 else "requests"
    what, host = f"({signals.refusal})", signals.closed_host or "HOST"
    if signals.refusal is None:
        what = (
            f"({REFUSED_BY}), or its portal was closed already (`lawc rates` shows by whom and why)"
        )
    return [
        Finding(
            Check.BLOCKED,
            RunVerdict.BLOCKED,
            f"the source refused {count} {requests} {what}, so the run is incomplete and nothing "
            "is published. No process asks that portal until the owner opens it: first look at "
            f"the page that it sent (`lawc rates show {host}` gives the address), then "
            f"`lawc rates open {host} --rate N --by WHO --why WHY` (docs/operations.md section "
            "2.1). Never work around a block",
        )
    ]


def _weekday(baseline: Baseline) -> str:
    return calendar.day_name[baseline.weekday] if baseline.weekday is not None else "comparable"


def _thin(volume: VolumeSignal, baseline: Baseline, thresholds: HealthThresholds) -> str:
    return (
        f"the {baseline.days}-day baseline has {volume.samples} of the "
        f"{thresholds.baseline_min_runs} {_weekday(baseline)} runs it needs, so source.toml's "
        "band applies"
    )


def _volume(review: RunScreening, signals: Signals) -> list[Finding]:
    """Only `source.toml` says how few documents are too few. A comparison with earlier days
    cannot: it stopped ordinary quiet days, and let half a day pass (docs/health.md §4)."""
    volume = signals.volume
    key = review.run.source_key
    if volume.basis is VolumeBasis.SKIPPED or volume.volume >= volume.band[0]:
        return []
    reason = f"volume {volume.volume} is below {key}'s volume_min of {volume.band[0]}"
    return [Finding(Check.VOLUME, RunVerdict.QUARANTINED, reason)]


def _health(
    review: RunScreening, signals: Signals, baseline: Baseline, thresholds: HealthThresholds
) -> list[Finding]:
    """Rule 3: every quarantine check, in the order the reason lists them."""
    found: list[Finding] = []
    quarantine = RunVerdict.QUARANTINED
    if signals.schema_drift:
        versions = ", ".join(f"{name} ({count})" for name, count in signals.schema_drift.items())
        found.append(
            Finding(
                Check.SCHEMA_DRIFT,
                quarantine,
                f"documents declare schema versions that {review.run.source_key}'s "
                f"source.toml does not list: {versions}",
            )
        )
    if signals.parse_failure_rate > thresholds.parse_failure_rate_max and (
        review.run.kind is RunKind.BACKFILL or not signals.few_unreadable
    ):
        found.append(
            Finding(
                Check.PARSE_FAILURES,
                quarantine,
                f"{signals.parse_failures} of {signals.parse_attempts} fetched documents failed "
                f"to parse ({signals.parse_failure_rate:.0%}, limit "
                f"{thresholds.parse_failure_rate_max:.0%})",
            )
        )
    for field in signals.fields:
        if field.rate is not None and field.rate > thresholds.null_rate_max:
            found.append(
                Finding(
                    Check.NULL_RATE,
                    quarantine,
                    f"{field.path} is blank in {field.blank} of {field.total} values "
                    f"({field.rate:.0%}, limit {thresholds.null_rate_max:.0%})",
                )
            )
    if signals.fetch_failure_rate > thresholds.fetch_failure_rate_max:
        outcomes = ", ".join(f"{name} {count}" for name, count in sorted(signals.outcomes.items()))
        often = f", most often: {signals.fetch_reason}" if signals.fetch_reason else ""
        found.append(
            Finding(
                Check.FETCH_FAILURES,
                quarantine,
                f"{signals.fetch_failures} of {signals.fetch_attempts} documents could not be "
                f"fetched ({signals.fetch_failure_rate:.0%}, limit "
                f"{thresholds.fetch_failure_rate_max:.0%}), with fetch outcomes {outcomes}{often}",
                transient=signals.transient,
            )
        )
    found += _volume(review, signals)
    return found


def _unverified(review: RunScreening, signals: Signals, limits: UnverifiedLimits) -> list[Finding]:
    """Rule 4: too many documents kept as `unverified` hold the run for review."""
    kind = review.run.kind
    limit = limits.for_kind(kind)
    if signals.unverified_rate <= limit:
        return []
    which = "backfill limit" if kind is RunKind.BACKFILL else "limit"
    return [
        Finding(
            Check.UNVERIFIED,
            RunVerdict.HELD,
            f"{signals.unverified} of {signals.parse_attempts} fetched documents "
            f"({signals.unverified_rate:.0%}, {which} {limit:.0%}) are unverified: the "
            "source's declared size and hash both differ from the file it serves (a stale "
            f"record); review a sample, then `lawc release {review.run.id}`",
        )
    ]


# --- composing the rules -------------------------------------------------------------- #


def _share(review: RunReview) -> str:
    changes = review.changes
    return (
        f"{changes.changed_works} of {changes.published_works} published works changed or "
        f"withdrawn ({changes.changed_share:.0%})"
    )


def _volume_note(
    review: RunReview, signals: Signals, baseline: Baseline, thresholds: HealthThresholds
) -> str:
    volume = signals.volume
    key = review.run.source_key
    if volume.basis is VolumeBasis.SKIPPED:
        return f"{volume.volume} documents; a backfill's volume is not compared"
    if volume.basis is VolumeBasis.BAND:
        low, high = volume.band
        if volume.volume > high:
            where = f"above {key}'s volume_max of {high}: a busy day"
        else:
            where = f"within {key}'s band of {low}-{high}"
        return f"{volume.volume} documents, {where} ({_thin(volume, baseline, thresholds)})"
    busy = volume.score is not None and volume.score >= thresholds.volume_z
    return (
        f"{volume.volume} documents against the median {volume.median:g} of "
        f"{volume.samples} {_weekday(baseline)} runs{': a busy day' if busy else ''}"
    )


def _publishable(
    review: RunReview, signals: Signals, baseline: Baseline, thresholds: HealthThresholds
) -> Verdict:
    threshold = review.config.health.change_threshold
    return Verdict(
        RunVerdict.PUBLISHABLE,
        f"the run passed its health checks ({_volume_note(review, signals, baseline, thresholds)}"
        f"); {_share(review)}, within the change threshold of {threshold:.0%}{_refused(signals)}",
    )


def _refused(signals: Signals) -> str:
    """How many documents a published run leaves out, for the end of its reason, and the web
    pages that came in place of one: a page is no document, and can come back each day."""
    counts = ((signals.fetch_failures, "fetched"), (signals.parse_failures, "read"))
    parts = [f"{count} could not be {what}" for count, what in counts if count]
    left_out = f"; documents left out: {' and '.join(parts)}" if parts else ""
    if not (pages := signals.web_pages):
        return left_out
    came = f"{pages} web {'page' if pages == 1 else 'pages'} in place of a document or a list"
    return f"{left_out}; {came}" + (f", such as: {signals.web_page}" if signals.web_page else "")


def _as_finding(check: Check, verdict: Verdict | None, *, transient: bool = False) -> list[Finding]:
    return [] if verdict is None else [Finding(check, verdict.verdict, verdict.reason, transient)]


def _joined(findings: list[Finding]) -> ScreeningRule:
    """A rule that objects with every finding's reason, or not at all."""

    def rule(review: RunScreening) -> Verdict | None:
        if not findings:
            return None
        if findings[0].verdict is RunVerdict.BLOCKED:
            return Verdict(RunVerdict.BLOCKED, "; ".join(f.reason for f in findings))
        reasons = "; ".join(finding.reason for finding in findings)
        return Verdict(RunVerdict.QUARANTINED, f"health checks failed: {reasons}; {NOT_PUBLISHED}")

    return rule


def _holding(findings: list[Finding]) -> ScreeningRule:
    """A rule that holds the run with every finding's reason, or does not object."""

    def rule(review: RunScreening) -> Verdict | None:
        if not findings:
            return None
        return Verdict(RunVerdict.HELD, "; ".join(finding.reason for finding in findings))

    return rule


def _first_batch(others: list[Finding]) -> VerdictRule:
    """`first_batch_rule`, with every other reason to hold the run: whoever releases the batch
    publishes this run next, and must have read them all."""

    def rule(review: RunReview) -> Verdict | None:
        verdict = first_batch_rule(review)
        if verdict is None or not others:
            return verdict
        also = "; ".join(finding.reason for finding in others)
        return replace(verdict, reason=f"{verdict.reason}. There is more to look at: {also}")

    return rule


def _rejecting(
    review: RunScreening, signals: Signals, baseline: Baseline, thresholds: HealthThresholds
) -> list[tuple[ScreeningRule, list[Finding]]]:
    """Rules 1 to 3, in order, each with its findings: those that need no change summary."""
    blocked = _blocked(signals)
    passing = signals.failed_in_passing or signals.stop_is_passing
    completion = _as_finding(Check.COMPLETION, completion_rule(review), transient=passing)
    health = _health(review, signals, baseline, thresholds)
    return [
        (_joined(blocked), blocked),
        (completion_rule, completion),
        (_joined(health), health),
    ]


def screen(
    screening: RunScreening, baseline: Baseline, thresholds: HealthThresholds | None = None
) -> Assessment | None:
    """The verdict of rules 1 to 3 on a run not applied yet, or None if none objects.

    The rules, their order and their reasons are `assess`'s, so for a run this rejects both
    give the same verdict and causes.
    """
    thresholds = thresholds or HealthThresholds()
    signals = measure(screening, baseline, thresholds)
    rules = _rejecting(screening, signals, baseline, thresholds)
    verdict = first_verdict(screening, *(rule for rule, _ in rules))
    if verdict is None:
        return None
    return Assessment(
        verdict=verdict,
        signals=signals,
        findings=tuple(finding for _, found in rules for finding in found),
        causes=tuple(next(found for rule, found in rules if rule(screening) == verdict)),
    )


def assess(
    review: RunReview,
    baseline: Baseline,
    thresholds: HealthThresholds | None = None,
    *,
    limits: UnverifiedLimits | None = None,
) -> Assessment:
    """The run's verdict, from its signals and W6's rules, in the order of section 3.

    `limits` default to the process's settings (`UnverifiedLimits.from_settings()`).
    """
    thresholds = thresholds or HealthThresholds()
    limits = limits or UnverifiedLimits.from_settings()
    signals = measure(review, baseline, thresholds)
    unverified = _unverified(review, signals, limits)
    held = _as_finding(Check.HOLD, hold_rule(review))
    first_batch = _as_finding(Check.FIRST_BATCH, first_batch_rule(review))

    rules: list[tuple[VerdictRule, list[Finding]]] = [
        *_rejecting(review, signals, baseline, thresholds),
        (_first_batch([*unverified, *held]), first_batch),
        (_holding(unverified), unverified),
        (hold_rule, held),
    ]
    verdict = first_verdict(review, *(rule for rule, _ in rules))
    causes: list[Finding] = []
    if verdict is None:
        verdict = _publishable(review, signals, baseline, thresholds)
    else:
        causes = next(found for rule, found in rules if rule(review) == verdict)
    short = marks(review.run, baseline.known, thresholds)
    return Assessment(
        verdict=replace(verdict, reason=verdict.reason + described(short), marks=short),
        signals=signals,
        findings=tuple(finding for _, found in rules for finding in found),
        causes=tuple(causes),
        weekday=baseline.weekday,
    )

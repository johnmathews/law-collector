"""Signals: what the health evaluator measures about one run (docs/health.md §2 and §4).

Everything here is pure. The inputs are the run's row (`RunFacts`: counts and `stats`,
as `lawc.runs.service` writes them) and a `Baseline` that `lawc.health.baseline` reads
from earlier runs.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from statistics import median as _median
from typing import Any

from lawc.db.models import RunKind
from lawc.health.known_again import KnownAgain
from lawc.health.reasons import first_at, most_frequent, quoted
from lawc.health.thresholds import HealthThresholds
from lawc.pipeline.verdicts import RunScreening
from lawc.runs.failures import WEB_PAGE

MAD_TO_SIGMA = 1.4826
"""Scales a MAD to a standard deviation's size for normally distributed data."""
SCALE_FLOOR_SHARE = 0.1
"""The robust score's scale is at least this share of the median (a constant history)."""
SCALE_FLOOR_DOCUMENTS = 1.0
"""... and at least one document (a median near zero)."""

PARSE_STAGES = ("parse", "invalid_document")
FETCH_STAGES = (
    "fetch",
    WEB_PAGE,
    "hash_mismatch",
    "host_not_allowed",
    "snapshot_missing",  # a re-parse found no stored raw file (lawc reparse, W38)
    "snapshot_ambiguous",  # ... or more than one
    "not_rediscovered",  # ... or a recorded parse failure its replayed discovery left out
)
MANY_WORKS, HALF = 3, 0.5
"""From three unreadable works, or over half of the documents, the format may have changed."""
INTEGRITY_STAGES = ("hash_mismatch", "host_not_allowed")
TRANSIENT_OUTCOMES = ("error", "throttled")
PERSISTENT_OUTCOMES = ("not_found", "gone")


@dataclass(frozen=True, slots=True)
class Baseline:
    """What earlier runs say is normal for this source on this weekday.

    `volumes` are those of the comparable earlier runs, one a day (section 4 of the doc);
    `weekday` is the run's weekday in the source's timezone (0 is Monday); `days` the
    window looked back over. `last_good_at` is when the source's latest publishable run
    (other than this one) finished, and `run_finished_at` when this run finished. `known`:
    the documents of earlier runs that this run had to list again.
    """

    volumes: tuple[int, ...] = ()
    weekday: int | None = None
    days: int = 28
    last_good_at: datetime | None = None
    run_finished_at: datetime | None = None
    known: KnownAgain = field(default_factory=KnownAgain)


class VolumeBasis(StrEnum):
    """What the volume was compared with."""

    BASELINE = "baseline"  # the median of earlier runs
    BAND = "band"  # source.toml's volume_min/volume_max: too few earlier runs
    SKIPPED = "skipped"  # a backfill: its volume depends on its window


@dataclass(frozen=True, slots=True)
class VolumeSignal:
    """The run's volume, and how it compares. `score` is `(volume - median) / scale`."""

    volume: int
    basis: VolumeBasis
    samples: int
    band: tuple[int, int]
    median: float | None = None
    mad: float | None = None
    scale: float | None = None
    score: float | None = None


@dataclass(frozen=True, slots=True)
class FieldRate:
    """Blank values of one required field over the run's parsed documents."""

    path: str
    blank: int
    total: int

    @property
    def rate(self) -> float | None:
        """`blank / total`, or None when the run had no values of this field."""
        return self.blank / self.total if self.total else None


@dataclass(frozen=True, slots=True)
class Signals:
    """Every measurement of one run that the checks read."""

    volume: VolumeSignal
    fields: tuple[FieldRate, ...]
    parse_failures: int
    parse_attempts: int
    fetch_failures: int
    fetch_attempts: int
    integrity_failures: int
    outcomes: Mapping[str, int]
    schema_drift: Mapping[str, int]
    unverified: int = 0
    unreadable_works: int | None = None
    """How many works had a document that failed to parse; None for a run that did not count."""
    outcomes_by_host: Mapping[str, Mapping[str, int]] = field(default_factory=dict)
    stopped: str | None = None
    """Why a run ended early through no fault of its collector: `lock`, `database`, `pause`,
    `no_answer` or `key`."""
    stopped_host: str | None = None
    """The host that asked for the pause or gave no answer; None for the others."""
    fetch_reason: str | None = None
    """The most frequent reason of the named downloads that failed."""
    web_pages: int = 0
    """The web pages that came in place of a document or a list."""
    web_page_documents: int = 0
    """Of the run's normal part: the documents that ended in one."""
    set_aside: Mapping[str, int] = field(default_factory=dict)
    """Of `outcomes`, those of documents that came in another format or ended in a web page."""
    not_acceptable: int = 0
    """The documents whose last answer was a 406, which `outcomes` counts as an `error`: the
    portal works and has no such file."""
    web_page: str | None = None
    """The reason of the first web page among the named failures."""
    refusal: str | None = None
    """What the portal answered to the request that it refused."""
    closed_host: str | None = None

    @property
    def unverified_rate(self) -> float:
        """Fetched documents kept as `unverified` (a stale declared size and hash), as a
        share of the documents fetched (`run.fetched_count`)."""
        return self.unverified / self.parse_attempts if self.parse_attempts else 0.0

    @property
    def parse_failure_rate(self) -> float:
        return self.parse_failures / self.parse_attempts if self.parse_attempts else 0.0

    @property
    def few_unreadable(self) -> bool:
        """The parse failures are of one or two works and of at most half of the documents: on
        a quiet day one act in four languages is a large share, and says little about the rest."""
        works = self.unreadable_works
        return works is not None and works < MANY_WORKS and self.parse_failure_rate <= HALF

    @property
    def fetch_failure_rate(self) -> float:
        return self.fetch_failures / self.fetch_attempts if self.fetch_attempts else 0.0

    @property
    def blocked(self) -> int:
        return self.outcomes.get("blocked", 0)

    @property
    def transient_outcomes(self) -> int:
        return self._of_failed_documents(TRANSIENT_OUTCOMES) - self.not_acceptable

    @property
    def persistent_outcomes(self) -> int:
        return self._of_failed_documents(PERSISTENT_OUTCOMES) + self.not_acceptable

    def _of_failed_documents(self, names: tuple[str, ...]) -> int:
        return sum(self.outcomes.get(n, 0) - self.set_aside.get(n, 0) for n in names)

    @property
    def transient(self) -> bool:
        """The fetch failures look passing: network errors, 5xx, 429 and web pages outnumber
        404/406/410, and no document failed a hash or host check. A document that ended in a web
        page counts as that alone, also when its download went well and a reader knew the page.
        A 404 for one format counts only when the document came in no other."""
        return self._outnumber(self.transient_outcomes + self.web_page_documents)

    @property
    def failed_in_passing(self) -> bool:
        """The same for a run that failed: a document that ended in a web page did not end the
        run, so it does not count. An answer to a list does."""
        return self._outnumber(self.transient_outcomes)

    def _outnumber(self, passing: int) -> bool:
        return self.integrity_failures == 0 and passing > max(0, self.persistent_outcomes)

    @property
    def stop_is_passing(self) -> bool:
        """The run was stopped (`stopped`), and no document failed a hash or host check."""
        return self.stopped is not None and self.integrity_failures == 0

    @property
    def failing_host(self) -> str | None:
        """The host with the most network errors, 5xx and 429, for a fallback to avoid.

        Of a stopped run it is the host that asked for the pause or gave no answer: a lost lock
        or an absent database is no host's fault. None too when no host had any, when two had
        equally many, and for a run stored before its outcomes were counted per host (W46)."""
        if self.stopped is not None:
            return self.stopped_host
        counts = {
            host: sum(outcomes.get(name, 0) for name in TRANSIENT_OUTCOMES)
            for host, outcomes in self.outcomes_by_host.items()
        }
        most = max(counts.values(), default=0)
        hosts = [host for host, count in counts.items() if count == most]
        return hosts[0] if most > 0 and len(hosts) == 1 else None


def median(values: Sequence[float]) -> float:
    """The middle value (the mean of the two middle ones for an even count)."""
    return float(_median(values))


def mad(values: Sequence[float]) -> float:
    """The median absolute deviation from the median: how much the values normally wobble."""
    center = median(values)
    return median([abs(value - center) for value in values])


def volume_signal(
    volume: int,
    kind: RunKind,
    baseline: Baseline,
    *,
    band: tuple[int, int],
    min_runs: int,
) -> VolumeSignal:
    """Compare `volume` with the baseline, or with the band while the baseline is thin."""
    samples = len(baseline.volumes)
    if kind is RunKind.BACKFILL:
        return VolumeSignal(volume, VolumeBasis.SKIPPED, samples, band)
    if samples < min_runs:
        return VolumeSignal(volume, VolumeBasis.BAND, samples, band)
    center = median(baseline.volumes)
    spread = mad(baseline.volumes)
    scale = max(MAD_TO_SIGMA * spread, SCALE_FLOOR_SHARE * center, SCALE_FLOOR_DOCUMENTS)
    return VolumeSignal(
        volume,
        VolumeBasis.BASELINE,
        samples,
        band,
        median=center,
        mad=spread,
        scale=scale,
        score=(volume - center) / scale,
    )


def _counts(value: Any) -> dict[str, int]:
    """A `{name: count}` mapping from the run's stats; anything else reads as empty."""
    if not isinstance(value, Mapping):
        return {}
    return {str(name): int(count) for name, count in value.items() if isinstance(count, int)}


def _name(value: Any) -> str | None:
    """A name from the run's stats; anything but text reads as None."""
    return value if isinstance(value, str) else None


def _count(value: Any) -> int:
    """A count from the run's stats; anything but a whole number reads as 0."""
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _field_rates(stats: Mapping[str, Any], paths: Sequence[str]) -> tuple[FieldRate, ...]:
    recorded = stats.get("required_fields")
    if not isinstance(recorded, Mapping):
        return ()
    rates = []
    for path in paths:
        counts = recorded.get(path)
        if isinstance(counts, Mapping):
            rates.append(FieldRate(path, int(counts.get("blank", 0)), int(counts.get("total", 0))))
    return tuple(rates)


def _counts_by_host(value: object) -> dict[str, dict[str, int]]:
    if not isinstance(value, Mapping):
        return {}
    return {str(host): _counts(outcomes) for host, outcomes in value.items()}


def _drift(stats: Mapping[str, Any]) -> dict[str, int]:
    drift = stats.get("schema_drift")
    return _counts(drift.get("undeclared")) if isinstance(drift, Mapping) else {}


def measure(review: RunScreening, baseline: Baseline, thresholds: HealthThresholds) -> Signals:
    """Every signal of the run. None needs its change summary, so a run can be measured
    before it is applied."""
    run, health = review.run, review.config.health
    stats = run.stats
    failures = _counts(stats.get("failures"))
    fetch_failures = sum(failures.get(stage, 0) for stage in FETCH_STAGES)
    return Signals(
        volume=volume_signal(
            run.discovered_count,
            run.kind,
            baseline,
            band=(health.volume_min, health.volume_max),
            min_runs=thresholds.baseline_min_runs,
        ),
        fields=_field_rates(stats, health.required_fields),
        parse_failures=sum(failures.get(stage, 0) for stage in PARSE_STAGES),
        parse_attempts=run.fetched_count,
        fetch_failures=fetch_failures,
        fetch_attempts=run.fetched_count + fetch_failures,
        integrity_failures=sum(failures.get(stage, 0) for stage in INTEGRITY_STAGES),
        outcomes=_counts(stats.get("fetch_outcomes")),
        schema_drift=_drift(stats),
        unverified=_count(stats.get("unverified")),
        unreadable_works=_count(stats["unreadable_works"]) if "unreadable_works" in stats else None,
        outcomes_by_host=_counts_by_host(stats.get("fetch_outcomes_by_host")),
        stopped=_name(stats.get("stopped")),
        stopped_host=_name(stats.get("stopped_host")),
        fetch_reason=most_frequent(stats, FETCH_STAGES),
        web_pages=_count(stats.get("web_pages")),
        web_page_documents=failures.get(WEB_PAGE, 0),
        set_aside=_counts(stats.get("outcomes_set_aside")),
        not_acceptable=_count(stats.get("not_acceptable")),
        web_page=first_at(stats, WEB_PAGE),
        refusal=quoted(_name(stats.get("refused"))),
        closed_host=_name(stats.get("closed_host")),
    )

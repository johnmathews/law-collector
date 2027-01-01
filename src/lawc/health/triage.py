"""Triage: what should happen after a verdict (docs/health.md §6).

`triage` is a pure function from an assessment to actions. The pipeline already enforces
the verdict (only `publishable` publishes); the actions are for the healer (W12) to carry
out: retry a run, try a fallback route, open an incident.
"""

from dataclasses import dataclass
from enum import StrEnum

from lawc.db.models import RunKind, RunVerdict
from lawc.health.checks import Assessment, Check
from lawc.health.known_again import shortfall
from lawc.pipeline.verdicts import RunScreening
from lawc.runs.service import AGAIN_AFTER, SHORT

SATURDAY = 5


class Action(StrEnum):
    """One thing to do about a judged run. The values label `lawc_health_triage_actions_total`."""

    RETRY = "retry"  # collect again soon: the failure looks passing
    BACK_OFF_AND_ALERT = "back_off_and_alert"  # the source refused us: wait, tell the owner
    QUARANTINE = "quarantine"  # nothing publishes; the raw data stays staged
    TRY_FALLBACK_ROUTE = "try_fallback_route"  # collect through the collector's next route
    OPEN_INCIDENT = "open_incident"  # the healer investigates (W12)
    AWAIT_RELEASE = "await_release"  # the owner reviews a held run (`lawc release`)


TRANSIENT = (Action.QUARANTINE, Action.RETRY)
DRIFT = (Action.QUARANTINE, Action.TRY_FALLBACK_ROUTE, Action.OPEN_INCIDENT)


@dataclass(frozen=True, slots=True)
class TriageDecision:
    """A judged run and what to do about it: what W12's `on_triage` hook receives.

    `checks` are the deciding checks; `route` is the route the run collected through
    (`run.stats["route"]`), the one a fallback should move away from. `failing_host` is
    the host a transient run failed on most (`Signals.failing_host`): when a retry fails
    too, the triage job falls back to a route that does not need it. `short`: the run got
    too little (`lawc.health.known_again`), so although it published it closes no incident;
    with `retry` among its actions the same route is read once more (`lawc.runs.jobs`).
    """

    run_id: int
    source_key: str
    verdict: RunVerdict
    reason: str
    actions: tuple[Action, ...]
    checks: tuple[Check, ...]
    route: str | None
    transient: bool
    failing_host: str | None = None
    short: bool = False


def _collect_again(assessment: Assessment, review: RunScreening) -> bool:
    """A daily run that missed known documents, or that found nothing on a weekday, is made
    once more: never a run that was itself made once more, and never after a request that ended
    refused or with a 429. A 429 that a later try made good only slows the source's pace, and
    so does one of the look-back."""
    if AGAIN_AFTER in review.run.stats:
        return False
    why = assessment.verdict.marks.get(SHORT, {}).get("why")
    weekday = assessment.weekday is None or assessment.weekday < SATURDAY
    too_little = why == "missing" or (why == "empty" and weekday)
    outcomes = assessment.signals.outcomes
    refused = outcomes.get("blocked", 0) + outcomes.get("throttled", 0)
    return too_little and review.run.kind is RunKind.SCHEDULED and not refused


def triage(assessment: Assessment, review: RunScreening) -> TriageDecision:
    """The actions for a judged run: none, a release, a back-off, a retry, or drift's three."""
    verdict = assessment.verdict.verdict
    causes = assessment.causes
    passing = bool(causes) and all(finding.transient for finding in causes)
    transient = passing and verdict is RunVerdict.QUARANTINED
    actions: tuple[Action, ...]
    if verdict is RunVerdict.PUBLISHABLE:
        actions = (Action.RETRY,) if _collect_again(assessment, review) else ()
    elif verdict is RunVerdict.HELD:
        actions = (Action.AWAIT_RELEASE,)
    elif verdict is RunVerdict.BLOCKED:
        actions = (Action.BACK_OFF_AND_ALERT,)
    else:
        actions = TRANSIENT if transient else DRIFT
    route = review.run.stats.get("route")
    return TriageDecision(
        run_id=review.run.id,
        source_key=review.run.source_key,
        verdict=verdict,
        reason=assessment.verdict.reason,
        actions=actions,
        checks=tuple(finding.check for finding in causes),
        route=route if isinstance(route, str) else None,
        transient=transient,
        failing_host=assessment.signals.failing_host if transient else None,
        short=shortfall(assessment.verdict.marks) is not None,
    )

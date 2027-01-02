"""Why a run was not published, as one word from a fixed list, for the dashboard (W66).

`run.verdict_reason` can quote a document or what a person typed, and neither may reach
Prometheus. So this returns a word of `CAUSES` and never a piece of the text. Each pattern is
anchored at the start of a sentence that `lawc.health.checks` or `lawc.pipeline` writes, so
words further on, such as a parser's error, cannot decide. A text that is worded anew becomes
"other", and a test then fails.
"""

import re

from lawc.db.models import RunVerdict
from lawc.health.checks import Check

APPLY, PROVIDER_ERROR, PUBLISH_DIED = "apply", "provider_error", "publish_died"
"""Our own code failed. `lawc_health_quarantines_total` counts the last one as `apply` too."""
_REJECTED = (
    (Check.COMPLETION, r"the run \w+ before discovery finished"),
    (Check.SCHEMA_DRIFT, r"documents declare schema versions that "),
    (Check.PARSE_FAILURES, r"\d+ of \d+ fetched documents failed to parse "),
    (Check.NULL_RATE, r"\S+ is blank in \d+ of \d+ values "),
    (Check.FETCH_FAILURES, r"\d+ of \d+ documents could not be fetched "),
    (Check.VOLUME, r"volume \d+ is below "),
    (APPLY, r"could not compute the change set: "),
    (PROVIDER_ERROR, r"the verdict provider failed \("),
    (PUBLISH_DIED, r"its publish died \d+ times "),
)
_FAILED = "health checks failed: "
_FIRST_BATCH = r"\d+ documents of \S+ would be public after this run, and a new source has "
_UNVERIFIED = r"\d+ of \d+ fetched documents \(.+?\) are unverified: "
_CHANGED = r"\d+ of \d+ published works changed or withdrawn "

NONE, CORRECTION, TOO_MANY_CHANGES, OTHER = "none", "correction", "too_many_changes", "other"
CAUSES = (
    NONE,
    *(check.value for check in Check if check is not Check.HOLD),
    CORRECTION,
    TOO_MANY_CHANGES,
    APPLY,
    PROVIDER_ERROR,
    PUBLISH_DIED,
    OTHER,
)


def cause(verdict: RunVerdict, reason: str | None, *, corrects: bool) -> str:
    """The word for a stored verdict; of several failed checks, the first the reason names.
    `corrects`: the run corrects published documents (`CORRECTS` in its stats)."""
    text = reason or ""
    if verdict is RunVerdict.PUBLISHABLE:
        return NONE
    if verdict is RunVerdict.BLOCKED:
        return Check.BLOCKED.value
    if verdict is RunVerdict.HELD:
        if re.match(_FIRST_BATCH, text):
            return Check.FIRST_BATCH.value
        if re.match(_UNVERIFIED, text):
            return Check.UNVERIFIED.value
        if re.match(_CHANGED, text):
            return CORRECTION if corrects else TOO_MANY_CHANGES
        return OTHER
    text = text.removeprefix(_FAILED)
    return next((str(word) for word, start in _REJECTED if re.match(start, text)), OTHER)


def failed_checks(reason: str | None) -> tuple[str, ...]:
    """Every check that a rejected run's reason names, in its order; none for other texts."""
    parts = (reason or "").removeprefix(_FAILED).split("; ")
    words = (str(word) for part in parts for word, start in _REJECTED if re.match(start, part))
    return tuple(dict.fromkeys(words))

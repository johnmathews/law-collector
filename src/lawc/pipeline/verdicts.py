"""The verdict seam: who decides whether a run publishes, and W6's own rules.

After a run, the pipeline computes the run's change set against the published state and
asks a `VerdictProvider` for the verdict (`publishable`, `quarantined`, `held` or
`blocked`) with a reason. Only `publishable` publishes.

Some verdicts need no change set: a failed run is `quarantined` whatever it would change.
A provider that is also a `ScreeningProvider` is asked for those first, before anything
is applied, so a run it rejects then writes none of its documents.

- `completion_rule`: a run that did not succeed is `quarantined`.
- `hold_rule`: a run whose changed share is above the source's
  `health.change_threshold` is `held` for review (`lawc release`), and so is every
  correction of published documents (`CORRECTS`), whatever its share.
- `first_batch_rule`: a run that would make more documents of a new source public than its first
  batch may have is `held` (`lawc.pipeline.batch`). `publish_run` applies it after any provider.
- `DefaultVerdictProvider` applies the three: completion, first batch, hold.
  `default_verdict_provider()` returns W10's health evaluator (`lawc.health.HealthEvaluator`)
  instead, which composes them with its own checks through `first_verdict` (docs/health.md §3).

docs/pipeline.md §2 explains the changed share and the seam.
"""

from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable

from sqlalchemy.ext.asyncio import AsyncSession

from lawc.collectors.source_config import SourceConfig
from lawc.db.models import RunKind, RunStatus, RunVerdict
from lawc.pipeline.batch import OverFirstBatch

CORRECTS = "corrects"
"""The `run.stats` key of a run that reads published documents again (`lawc.runs.correct`).
In the stats, not in the provider: a worker that takes up a dead publish holds it too."""


@dataclass(frozen=True, slots=True)
class Verdict:
    """A run's verdict and the reason a person reads (`run.verdict_reason`)."""

    verdict: RunVerdict
    reason: str
    marks: Mapping[str, Any] = field(default_factory=dict)
    """What else the run's row must say, as keys of `run.stats` (`lawc.health.known_again`)."""


@dataclass(frozen=True, slots=True)
class RunFacts:
    """What the `run` row says about the run being judged."""

    id: int
    source_id: int
    source_key: str
    kind: RunKind
    status: RunStatus
    error: str | None
    discovered_count: int
    fetched_count: int
    parsed_count: int
    failed_count: int
    stats: dict[str, Any]


MAX_KEPT_TEXTS = 1000
"""How many documents `kept_texts` names in a run's row: what one look-back can collect."""
_NOT_PLAIN = frozenset(
    {"events", "kept", "lost", "changed_work_ids", "created_work_ids", "kept_work_ids"}
)
"""The fields of `ChangeSummary` that `as_json` writes in another form, or not at all."""


@dataclass
class ChangeSummary:
    """What publishing a run's staged items does, or would do, to the published state.

    Documents: `new_works`, `new_expressions` (a first expression in a language),
    `new_versions` (an expression with a predecessor), `historical` (a version older
    than every visible one in its language: stored, no event), `corrections` (an
    expression's own text changed), `metadata_updates`, `unchanged`, `stale` (older than
    what is published: an older copy, or a version tied with a newer one) and
    `skipped_withdrawn`. `changed` counts the documents that clients hear of: new versions
    that differ from their predecessor in text or in state, corrections, and versions that got
    another state in place. Withdrawals: `withdrawn`
    (tombstoned now), `already_withdrawn`, `unknown_withdrawals`, and
    `superseded_withdrawals` (the source served the item again after withdrawing it).
    `kept` counts, per field, the documents whose source left the field out while a value was
    published, which stays (`NormalizedDocument.unstated`), and `kept_works` their works.
    `kept_texts` names the documents whose text stayed because the new file was a second
    choice: the look-back reads them again (`lawc.runs.look_back`).
    `lost` counts, per field, the published values that the new document no longer has: an
    entry of a metadata list or a whole metadata field, an end date that went away or moved
    to a later day, and a law's type. Other columns are not counted.
    `effects_added`, `effects_changed` and `effects_removed` count the amendments that are not in
    a law's text yet (`lawc.pipeline.effects`). They are no change of the law: no other count and
    no rule reads them.
    `events` counts change events by kind. `computed` is whether the whole run was applied
    to get these counts: False for a run rejected without applying it, whose counts are 0,
    and for one whose apply failed part-way.

    The changed share, which the hold rule reads, is measured against the source's whole
    published collection: the works changed or withdrawn by this run (each counted once,
    whatever its languages or versions) divided by `published_works`, the source's works
    visible before the run. The sources discover only what changed, so a share of the
    run's own items would be near 100% on every normal day. A work the run itself
    creates (`mark_created`) never counts, so the share never exceeds 100%.
    """

    documents: int = 0
    new_works: int = 0
    new_expressions: int = 0
    new_versions: int = 0
    historical: int = 0
    changed: int = 0
    corrections: int = 0
    metadata_updates: int = 0
    unchanged: int = 0
    stale: int = 0
    skipped_withdrawn: int = 0
    withdrawals: int = 0
    withdrawn: int = 0
    already_withdrawn: int = 0
    unknown_withdrawals: int = 0
    superseded_withdrawals: int = 0
    alias_conflicts: int = 0
    effects_added: int = 0
    effects_changed: int = 0
    effects_removed: int = 0
    published_works: int = 0
    computed: bool = False
    kept: Counter[str] = field(default_factory=Counter)
    lost: Counter[str] = field(default_factory=Counter)
    kept_texts: list[str] = field(default_factory=list)
    kept_work_ids: set[int] = field(default_factory=set, repr=False)
    events: Counter[str] = field(default_factory=Counter)
    changed_work_ids: set[int] = field(default_factory=set, repr=False)
    created_work_ids: set[int] = field(default_factory=set, repr=False)

    def mark_created(self, work_id: int) -> None:
        """Record that this run creates `work_id`: it was not published before the run."""
        self.created_work_ids.add(work_id)

    def mark_changed(self, work_id: int) -> None:
        """Record that this run changes or withdraws published data of `work_id`.

        A work this run created is ignored: only works visible before the run count.
        """
        if work_id not in self.created_work_ids:
            self.changed_work_ids.add(work_id)

    @property
    def changed_works(self) -> int:
        """The share's numerator: published works this run changes or withdraws."""
        return len(self.changed_work_ids)

    @property
    def changed_items(self) -> int:
        """Changed documents plus withdrawals applied (`run.changed_count`)."""
        return self.changed + self.withdrawn

    @property
    def changed_share(self) -> float:
        """Works changed or withdrawn over works published before the run; 0 if none were."""
        if not self.published_works:
            return 0.0
        return self.changed_works / self.published_works

    def as_json(self) -> dict[str, Any]:
        """The summary as JSON values (`run.stats["publish"]`, the CLI's output)."""
        names = [name for name in self.__dataclass_fields__ if name not in _NOT_PLAIN]
        values: dict[str, Any] = {name: getattr(self, name) for name in names}
        for name in ("events", "kept", "lost"):
            values[name] = dict(sorted(getattr(self, name).items()))
        values["kept_texts"] = self.kept_texts[:MAX_KEPT_TEXTS]
        values["kept_works"] = len(self.kept_work_ids)
        values["changed_works"] = self.changed_works
        values["changed_share"] = round(self.changed_share, 4)
        return values


@dataclass(frozen=True, slots=True, kw_only=True)
class RunScreening:
    """What is known about a run before its staged items are applied.

    There is no change summary yet, so a rule that takes a `RunScreening` cannot need one.
    `session` is the publish transaction's session, inside a savepoint: read from it (a
    28-day baseline, say), but do not commit or roll it back.
    """

    run: RunFacts
    config: SourceConfig
    session: AsyncSession


@dataclass(frozen=True, slots=True, kw_only=True)
class RunReview(RunScreening):
    """Everything a verdict provider is given: the run, and what publishing it would change.

    `session` sees the change set applied, inside the savepoint.
    """

    changes: ChangeSummary
    over_batch: OverFirstBatch | None = None
    """Set when the run would pass the limit of a new source whose first batch is not released."""


@runtime_checkable
class VerdictProvider(Protocol):
    """Decides a run's verdict. W6 ships `DefaultVerdictProvider`; W10 supplies its own."""

    async def judge(self, review: RunReview) -> Verdict:
        """The verdict on `review.run`. Raising quarantines the run (fail closed)."""
        ...


@runtime_checkable
class ScreeningProvider(VerdictProvider, Protocol):
    """A provider that can reject some runs before their change set is computed."""

    async def screen(self, screening: RunScreening) -> Verdict | None:
        """`quarantined` or `blocked` for a run that needs no change summary to be rejected.

        None for every other run: it is applied, and `judge` decides. For a run this
        rejects, `judge` is never asked, so both must agree on the verdict. Raising, or
        any other verdict, quarantines the run (fail closed).
        """
        ...


ScreeningRule = Callable[[RunScreening], Verdict | None]
"""A rule that reads only what is known before the run is applied."""
VerdictRule = Callable[[RunReview], Verdict | None]
"""A rule gives a verdict, or None when it has nothing against the run."""


def completion_rule(review: RunScreening) -> Verdict | None:
    """`quarantined` when the run did not succeed (it failed or was cancelled)."""
    run = review.run
    if run.status is RunStatus.SUCCEEDED:
        return None
    detail = f" ({run.error})" if run.error else ""
    return Verdict(
        RunVerdict.QUARANTINED,
        f"the run {run.status.value} before discovery finished{detail}, so what it staged "
        f"may be incomplete; nothing is published until a run of {run.source_key} completes",
    )


def _share(review: RunReview) -> str:
    changes = review.changes
    return (
        f"{changes.changed_works} of {changes.published_works} published works changed or "
        f"withdrawn ({changes.changed_share:.0%})"
    )


def hold_rule(review: RunReview) -> Verdict | None:
    """`held` when the changed share is above the source's `health.change_threshold`, or
    when the run corrects published documents: a person looks at each correction first."""
    if (corrects := review.run.stats.get(CORRECTS)) is not None:
        run = review.run
        return Verdict(
            RunVerdict.HELD,
            f"{_share(review)}; {run.failed_count} of {run.discovered_count} documents could not "
            f"be read and stay as they are, and {corrects.get('kept_documents', 0)} read "
            "differently in a field other than the text, which keeps its published value; "
            "a correction of published documents is always held: check the "
            "change summary in the run's stats and a sample of the staged texts, then publish "
            f"it with `lawc release {review.run.id}`",
        )
    threshold = review.config.health.change_threshold
    if review.changes.changed_share <= threshold:
        return None
    return Verdict(
        RunVerdict.HELD,
        f"{_share(review)}, above {review.run.source_key}'s change threshold of "
        f"{threshold:.0%}; check the change summary in the run's stats, then publish it "
        f"with `lawc release {review.run.id}`",
    )


def first_batch_rule(review: RunReview) -> Verdict | None:
    """`held` when the run would make more documents of a new source public than its first batch
    may have, until the owner has released that batch."""
    over = review.over_batch
    return None if over is None else Verdict(RunVerdict.HELD, over.reason)


def first_verdict[R: RunScreening](
    review: R, *rules: Callable[[R], Verdict | None]
) -> Verdict | None:
    """The verdict of the first rule that gives one, or None."""
    for rule in rules:
        verdict = rule(review)
        if verdict is not None:
            return verdict
    return None


class RulesVerdictProvider:
    """A provider that applies rules in order and finds a run `publishable` if none objects."""

    def __init__(self, *rules: VerdictRule) -> None:
        self.rules = rules

    async def judge(self, review: RunReview) -> Verdict:
        verdict = first_verdict(review, *self.rules)
        if verdict is not None:
            return verdict
        threshold = review.config.health.change_threshold
        return Verdict(
            RunVerdict.PUBLISHABLE,
            f"the run succeeded and {_share(review)}, within the change threshold of "
            f"{threshold:.0%}",
        )


class DefaultVerdictProvider(RulesVerdictProvider):
    """The pipeline's own rules: `completion_rule`, `first_batch_rule`, then `hold_rule`."""

    def __init__(self) -> None:
        super().__init__(completion_rule, first_batch_rule, hold_rule)

    async def screen(self, screening: RunScreening) -> Verdict | None:
        return completion_rule(screening)


def default_verdict_provider() -> VerdictProvider:
    """The provider scheduled jobs, `lawc run` and `lawc backfill` use: W10's health
    evaluator, with the thresholds the `LAWC_HEALTH_*` settings configure.

    It keeps these rules, composed with its own through `first_verdict`: `blocked`, then
    `completion_rule`, then W10's health checks, then `first_batch_rule`, then `hold_rule`
    (docs/health.md §3).
    """
    # Imported here, not at the top: lawc.health imports this module.
    from lawc.health import HealthEvaluator

    return HealthEvaluator.from_settings()

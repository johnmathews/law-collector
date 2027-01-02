"""Judging and publishing a run: its staged items against the published state, once.

`publish_run` runs one transaction:

1. lock the run's row (`FOR UPDATE`), check it finished and has no verdict yet, and take
   the source's publish lock (`pg_advisory_xact_lock(PUBLISH_LOCK_CLASS, source_id)`),
   so two publishes of one source never interleave;
2. in a savepoint, ask a `ScreeningProvider` whether the run's own statistics are enough
   to reject it (`quarantined` or `blocked`). If so, go to step 6: nothing is applied;
3. raise two settings for this transaction only (`_raise_write_settings`), so it writes
   less to disk, then apply every staged item in staging order against the state current
   now (`lawc.pipeline.apply`): works, aliases, expressions, provisions, versions,
   tombstones. This yields the change set (`ChangeSummary`) and the change events it
   would emit;
4. ask the `VerdictProvider`, inside the savepoint (it may read the applied state). An
   item that cannot be applied, or a provider that raises (here or in step 2), makes the
   run `quarantined`;
5. hold a `publishable` run all the same when it would make more documents of a new source
   public than its first batch may have (`lawc.pipeline.batch`). Keep the savepoint only for
   `publishable`, else roll it back;
6. write `run.verdict`, `verdict_reason`, `changed_count` and `stats["publish"]`, then,
   for a publishable run only, write down the versions it could not collect
   (`lawc.db.missing`) and append the change events, last, so the change-event
   triggers (one writer at a time, publishable runs only) hold their lock briefly.

After the commit, and only then, it counts the verdict and sets the `lawc_health_*`
gauges from the verdict it stored (`lawc.health.record_judged`), so they never show a
verdict the database does not hold (docs/health.md §7.1). Last, if the run was applied,
it merges the full-text index's pending list (`_merge_pending_list`), so searches stay
fast (docs/pipeline.md §1.2).

`release_run` publishes a held run the same way, against the state current at release,
without asking for a verdict again. It refuses one over the limit of step 5.
`quarantine_unpublished` gives the verdict `quarantined`, without applying anything, to a run
whose publish died too often (`lawc.pipeline.service.republish_run`). `takedown` withdraws a
work or an expression on request, outside any run. docs/pipeline.md §3, §6 and §7 give the rules.
"""

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from prometheus_client import Counter as PromCounter
from sqlalchemy import cast, func, insert, select, update
from sqlalchemy.dialects.postgresql import REGCLASS
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.collectors.source_config import SourceConfig
from lawc.db.missing import failed_versions, record_missing
from lawc.db.models import (
    ChangeEvent,
    Expression,
    Run,
    RunKind,
    RunStatus,
    RunVerdict,
    Source,
    Tombstone,
    TombstoneReason,
    Work,
)
from lawc.db.text_check import name_as_published, name_unsaved
from lawc.pipeline.apply import Applier, ApplyError, short_error, withdrawn_event
from lawc.pipeline.batch import over_first_batch, published_works
from lawc.pipeline.errors import (
    PublishFailedError,
    ReleaseRefusedError,
    RunAlreadyJudgedError,
    RunNotFinishedError,
    UnknownRunError,
    one_line,
)
from lawc.pipeline.staging import StagedItemError, stream_staged
from lawc.pipeline.verdicts import (
    CORRECTS,
    ChangeSummary,
    RunFacts,
    RunReview,
    RunScreening,
    ScreeningProvider,
    Verdict,
    VerdictProvider,
    first_batch_rule,
)
from lawc.runs.copies import kept_copies, what_to_do

log = logging.getLogger("lawc.pipeline")

MAX_NAMED_TEXTS = 50
"""How many documents with a kept text the log names."""
PUBLISH_LOCK_CLASS = 0x6C617770
"""The first key of the per-source publish lock ("lawp"); the second is the source id."""

TEXT_SEARCH_INDEX = "ix_provision_version_text_search"
"""The full-text (GIN) index a publish fills: the largest index, far larger than the cache."""

WRITE_SETTINGS = {"gin_pending_list_limit": "64MB", "work_mem": "64MB"}
"""Postgres settings raised for a transaction that applies a run (docs/pipeline.md §1.2).

New full-text entries wait in the index's pending list, and each time the list is full
they are merged into the index, `work_mem` at a time. Small batches rewrite the same index
pages many times over. Both are needed: one large and one small saves far less."""

CHANGE_EVENTS = PromCounter(
    "lawc_pipeline_change_events", "Change events published by runs.", ["source", "kind"]
)
VERDICTS = PromCounter("lawc_pipeline_verdicts", "Verdicts given to runs.", ["source", "verdict"])
EFFECTS = PromCounter(
    "lawc_pipeline_effects",
    "Amendments not yet in a law's text, whose stored rows a published run changed.",
    ["source", "change"],
)

FailedClosed = Literal["apply", "provider_error"]
"""Why `publish_run` quarantined a run without the provider's verdict: a staged item could
not be applied (`apply`), or the provider, or its triage hook, raised (`provider_error`).
`lawc_health_quarantines_total` counts the run under this `check` (docs/health.md §7.1)."""

# --- what publishing returns ------------------------------------------------------ #


@dataclass(frozen=True, slots=True)
class PublishOutcome:
    """A run's verdict and what publishing it did (or would have done).

    `changes` is the change set against the state at publish time; `events` is the
    number of change events written (0 unless `published`).
    """

    run_id: int
    source_key: str
    verdict: RunVerdict
    reason: str
    published: bool
    changes: ChangeSummary
    events: int

    def summary(self) -> dict[str, Any]:
        """The outcome as JSON-ready values."""
        return {
            "run_id": self.run_id,
            "source": self.source_key,
            "verdict": self.verdict.value,
            "verdict_reason": self.reason,
            "published": self.published,
            "events": self.events,
            "changes": self.changes.as_json(),
        }


# --- the publish transaction ------------------------------------------------------ #


@dataclass(frozen=True, slots=True)
class _LockedRun:
    facts: RunFacts
    verdict: RunVerdict | None
    verdict_reason: str | None


async def _lock_run(session: AsyncSession, run_id: int) -> _LockedRun | None:
    row = (
        await session.execute(
            select(
                Run.id,
                Run.source_id,
                Source.key,
                Run.kind,
                Run.status,
                Run.error,
                Run.discovered_count,
                Run.fetched_count,
                Run.parsed_count,
                Run.failed_count,
                Run.stats,
                Run.verdict,
                Run.verdict_reason,
            )
            .join(Source, Source.id == Run.source_id)
            .where(Run.id == run_id)
            .with_for_update(of=Run)
        )
    ).one_or_none()
    if row is None:
        return None
    facts = RunFacts(
        id=row.id,
        source_id=row.source_id,
        source_key=row.key,
        kind=RunKind(row.kind),
        status=RunStatus(row.status),
        error=row.error,
        discovered_count=row.discovered_count,
        fetched_count=row.fetched_count,
        parsed_count=row.parsed_count,
        failed_count=row.failed_count,
        stats=dict(row.stats),
    )
    verdict = RunVerdict(row.verdict) if row.verdict is not None else None
    return _LockedRun(facts=facts, verdict=verdict, verdict_reason=row.verdict_reason)


async def _lock_to_judge(session: AsyncSession, run_id: int) -> RunFacts:
    """The run, its row locked, if it still waits for a verdict; else raises why not."""
    locked = await _lock_run(session, run_id)
    if locked is None:
        raise UnknownRunError(run_id)
    if locked.facts.status is RunStatus.RUNNING:
        raise RunNotFinishedError(run_id)
    if locked.facts.status is RunStatus.CANCELLED:
        # Imported here, not at the top: lawc.runs imports lawc.pipeline.
        from lawc.runs.cancel import RunCancelledError

        raise RunCancelledError(run_id)
    if locked.verdict is not None:
        raise RunAlreadyJudgedError(run_id, locked.verdict.value)
    return locked.facts


async def source_publish_lock(session: AsyncSession, source_id: int) -> None:
    await session.execute(select(func.pg_advisory_xact_lock(PUBLISH_LOCK_CLASS, source_id)))


async def _raise_write_settings(session: AsyncSession) -> None:
    """Set `WRITE_SETTINGS` until this transaction ends, as `SET LOCAL` would."""
    await session.execute(
        select(*(func.set_config(name, value, True) for name, value in WRITE_SETTINGS.items()))
    )


async def _merge_pending_list(
    session_factory: async_sessionmaker[AsyncSession], *, source_key: str, run_id: int
) -> None:
    """Merge the full-text index's pending list, in a transaction of its own.

    Every search reads the whole list, so a full one slows them all. Call it after the
    transaction that applied a run ends, rolled back or not: a rollback leaves its entries
    in the list. The run's outcome is already stored, so a merge that fails is only logged;
    autovacuum merges the list later.
    """
    try:
        async with session_factory.begin() as session:
            await session.execute(
                select(func.gin_clean_pending_list(cast(TEXT_SEARCH_INDEX, REGCLASS)))
            )
    except Exception:
        log.warning(
            "could not merge the full-text index's pending list: searches are slower until "
            "autovacuum merges it",
            exc_info=True,
            extra={"source": source_key, "run_id": run_id},
        )


async def _apply_all(publisher: Applier, run_id: int) -> str | None:
    """Apply a run's staged items, streamed one at a time; return why it failed, or None.

    Memory stays flat however large the run (docs/pipeline.md §1.1): one staged document
    is held at a time, `Applier.apply` flushes each item's rows before the next is read,
    and the session's identity map holds flushed objects weakly, so nothing of an applied
    item is kept but the ids and pending events the applier needs.
    """
    try:
        async for entry in stream_staged(publisher.session, run_id):
            await publisher.apply(entry)
        await publisher.session.flush()
    except (StagedItemError, ApplyError) as error:
        return f"could not compute the change set: {error}"
    except Exception as error:  # reading the staged rows: no single item to name
        return f"could not compute the change set: {short_error(error)}"
    publisher.changes.computed = True
    return None


async def _screen(provider: VerdictProvider, screening: RunScreening) -> Verdict | None:
    """The provider's verdict on a run it can reject before it is applied, else None."""
    if not isinstance(provider, ScreeningProvider):
        return None
    verdict = await provider.screen(screening)
    if verdict is not None and verdict.verdict not in (RunVerdict.QUARANTINED, RunVerdict.BLOCKED):
        msg = f"screening can only reject a run, not find it {verdict.verdict.value}"
        raise ValueError(msg)
    return verdict


async def _fail_closed[V: Verdict | None](
    ask: Callable[[], Awaitable[V]], run_id: int
) -> tuple[V | Verdict, FailedClosed | None]:
    """The provider's answer; `quarantined`, and why, when it raises instead of answering."""
    try:
        return await ask(), None
    except Exception as error:  # fail closed: no verdict, no publication
        log.exception("the verdict provider failed", extra={"run_id": run_id})
        verdict = Verdict(
            RunVerdict.QUARANTINED,
            f"the verdict provider failed ({short_error(error)}), so the run is "
            "quarantined; nothing was published",
        )
        return verdict, "provider_error"


async def _record(
    session: AsyncSession,
    run: RunFacts,
    verdict: Verdict,
    changes: ChangeSummary,
    applied: Applier | None = None,
) -> tuple[int, datetime | None]:
    """Write the verdict on the run; for a publishable run, append its events, write
    down the versions it could not collect (`lawc.db.missing`) and give what it found wrong
    the ids that its texts were published under (`lawc.db.text_check`).

    Returns the number of events written and the run's `finished_at`, which the
    last-good gauge takes once the transaction commits.
    """
    publishable = verdict.verdict is RunVerdict.PUBLISHABLE
    names = applied.published_as if publishable and applied is not None else {}
    stats = {**name_unsaved(run.stats, names), **verdict.marks, "publish": changes.as_json()}
    finished_at: datetime | None = await session.scalar(
        update(Run)
        .where(Run.id == run.id)
        .values(
            verdict=verdict.verdict,
            verdict_reason=verdict.reason,
            changed_count=changes.changed_items,
            stats=stats,
        )
        .returning(Run.finished_at)
    )
    if not publishable:
        return 0, finished_at
    await record_missing(session, run.source_id, failed_versions(run.stats, run.id))
    if names:
        await name_as_published(session, run.source_id, run.id, names)
    events = applied.events if applied is not None else []
    if not events:
        return 0, finished_at
    await session.flush()  # the verdict first: the trigger checks it at each insert
    await session.execute(
        insert(ChangeEvent),
        [
            {
                "kind": event.kind,
                "work_id": event.work_id,
                "expression_id": event.expression_id,
                "previous_expression_id": event.previous_expression_id,
                "provision_id": event.provision_id,
                "provision_version_id": event.provision_version_id,
                "previous_provision_version_id": event.previous_provision_version_id,
                "run_id": run.id,
                "details": event.details,
            }
            for event in events
        ],
    )
    return len(events), finished_at


def _count(outcome: PublishOutcome) -> None:
    VERDICTS.labels(outcome.source_key, outcome.verdict.value).inc()
    if outcome.published:
        for kind, count in outcome.changes.events.items():
            CHANGE_EVENTS.labels(outcome.source_key, kind).inc(count)
        for change in ("added", "changed", "removed"):
            EFFECTS.labels(outcome.source_key, change).inc(
                getattr(outcome.changes, f"effects_{change}")
            )
    if texts := outcome.changes.kept_texts:
        log.info(
            "%d documents keep their text, because the new file is a second choice: %s",
            len(texts),
            ", ".join(texts[:MAX_NAMED_TEXTS]),
            extra={"source": outcome.source_key, "run_id": outcome.run_id},
        )
    log.info(
        "run judged: %s",
        outcome.verdict.value,
        extra={
            "source": outcome.source_key,
            "run_id": outcome.run_id,
            "verdict": outcome.verdict.value,
            "verdict_reason": outcome.reason,
            "events": outcome.events,
        },
    )


async def publish_run(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: int,
    *,
    config: SourceConfig,
    provider: VerdictProvider,
) -> PublishOutcome:
    """Judge a finished run and publish its staged items if the verdict is publishable.

    Raises `UnknownRunError`, `RunNotFinishedError`, `RunAlreadyJudgedError`, or
    `RunCancelledError` for a run that a person cancelled (nothing is written then).

    A run that a `ScreeningProvider` rejects on its own statistics is never applied. A
    staged item that cannot be applied, or a provider that raises, gives the verdict
    `quarantined`. The health gauges are set from the stored verdict after the commit; a
    transaction that fails moves none of them.
    """
    async with session_factory() as session, session.begin():
        run = await _lock_to_judge(session, run_id)
        await source_publish_lock(session, run.source_id)

        changes = ChangeSummary(published_works=await published_works(session, run.source_id))
        publisher = Applier(session, run, changes)
        savepoint = await session.begin_nested()
        screening = RunScreening(run=run, config=config, session=session)
        rejected, failed_closed = await _fail_closed(lambda: _screen(provider, screening), run_id)
        if rejected is not None:
            verdict = rejected
        else:
            await _raise_write_settings(session)
            failure = await _apply_all(publisher, run_id)
            if failure is not None:
                failed_closed = "apply"
                verdict = Verdict(
                    RunVerdict.QUARANTINED,
                    f"{failure}; nothing was published and the raw data stays staged",
                )
            else:
                over = await over_first_batch(
                    session,
                    source_id=run.source_id,
                    source_key=run.source_key,
                    run_id=run_id,
                    config=config,
                )
                review = RunReview(
                    run=run, config=config, changes=changes, session=session, over_batch=over
                )
                verdict, failed_closed = await _fail_closed(lambda: provider.judge(review), run_id)
                if verdict.verdict is RunVerdict.PUBLISHABLE:  # whatever provider says so
                    verdict = first_batch_rule(review) or verdict
        if verdict.verdict is RunVerdict.PUBLISHABLE:
            await savepoint.commit()
        else:
            await savepoint.rollback()
        written, finished_at = await _record(session, run, verdict, changes, publisher)

    outcome = PublishOutcome(
        run_id=run_id,
        source_key=run.source_key,
        verdict=verdict.verdict,
        reason=verdict.reason,
        published=verdict.verdict is RunVerdict.PUBLISHABLE,
        changes=changes,
        events=written,
    )
    _count(outcome)
    # Imported here, not at the top: lawc.health imports lawc.pipeline.verdicts.
    from lawc.health import record_judged

    record_judged(outcome, finished_at=finished_at, provider=provider, failed_closed=failed_closed)
    if rejected is None:
        await _merge_pending_list(session_factory, source_key=run.source_key, run_id=run_id)
    return outcome


async def quarantine_unpublished(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: int,
    *,
    reason: str,
    provider: VerdictProvider,
) -> PublishOutcome:
    """Quarantine a finished, unjudged run without applying its staged items.

    For a run whose publish died again and again (docs/pipeline.md §8): publishing it
    once more would die too. Nothing is published and the staged items stay. The health
    metrics count it as a failed apply (`check="apply"`), so the verdict gauge, and the
    "run quarantined" alert, show it. Raises what `publish_run` raises for a run that does
    not wait for a verdict.
    """
    async with session_factory() as session, session.begin():
        run = await _lock_to_judge(session, run_id)
        await source_publish_lock(session, run.source_id)
        changes = ChangeSummary(published_works=await published_works(session, run.source_id))
        verdict = Verdict(RunVerdict.QUARANTINED, reason)
        written, finished_at = await _record(session, run, verdict, changes)

    outcome = PublishOutcome(
        run_id=run_id,
        source_key=run.source_key,
        verdict=verdict.verdict,
        reason=verdict.reason,
        published=False,
        changes=changes,
        events=written,
    )
    _count(outcome)
    from lawc.health import record_judged  # not at the top: see publish_run

    record_judged(outcome, finished_at=finished_at, provider=provider, failed_closed="apply")
    return outcome


def _refusal(locked: _LockedRun | None, run_id: int) -> str | None:
    """Why `release_run` cannot release the run, or None for a held run."""
    if locked is None:
        return f"there is no run with id {run_id}; check the id (`lawc run` prints it as run_id)"
    run, verdict = locked.facts, locked.verdict
    cause = one_line(locked.verdict_reason or "not recorded")
    collect_again = f"`lawc run {run.source_key}`"
    if verdict is RunVerdict.HELD:
        return None
    if verdict is RunVerdict.PUBLISHABLE:
        return "it is already published; there is nothing to release"
    if verdict is RunVerdict.QUARANTINED:
        return (
            "it is quarantined, and a quarantined run is never published; fix the cause, then "
            f"collect again with {collect_again}. The cause: {cause}"
        )
    if verdict is RunVerdict.BLOCKED:
        return (
            "it is blocked: the source refused a request, or its portal was closed, so what it "
            "found is incomplete. Once the owner has opened the portal (`lawc rates` shows "
            f"which are closed), collect again with {collect_again}. The cause: {cause}"
        )
    if kept_copies(run.stats):
        return what_to_do(run.source_key)
    if run.status is RunStatus.RUNNING:
        return "it is still running; wait for it to finish, then release it if it is held"
    return (
        "it was never judged (it ended before the pipeline gave it a verdict), so only a "
        f"held run can be released; collect again with {collect_again}"
    )


async def _newer_correction(session: AsyncSession, run: RunFacts) -> str | None:
    """Why a held correction is too old to release, or None. A document that the newer one
    read and did not have to change does not show it, so this looks at the runs."""
    if CORRECTS not in run.stats:
        return None
    newer = await session.scalar(
        select(func.max(Run.id)).where(
            Run.source_id == run.source_id,
            Run.id > run.id,
            Run.verdict == RunVerdict.PUBLISHABLE,
            Run.stats.has_key(CORRECTS),
        )
    )
    if newer is None:
        return None
    return (
        f"a newer correction of {run.source_key} is published (run {newer}), and this one could "
        "put older text over it; correct its documents again, and release corrections in the "
        "order they ran"
    )


async def release_run(
    session_factory: async_sessionmaker[AsyncSession],
    run_id: int,
    *,
    reason: str | None = None,
) -> PublishOutcome:
    """Publish a held run against the state current now (`lawc release`).

    The hold rule is not applied again: a person reviewed the run. The limit of a new source's
    first batch is, against what is public now: the run can have been held for another reason, or
    before another run was published. After the commit the
    last-good gauge advances, and the verdict gauge shows `publishable` if it showed
    this run (docs/health.md §7.1). Raises
    `ReleaseRefusedError` for a run that is not held, for a correction older than a
    published one and for a run over that limit, and `PublishFailedError` when a
    staged item cannot be applied (the run stays held, nothing is published).
    """
    applied = False
    try:
        async with session_factory() as session, session.begin():
            locked = await _lock_run(session, run_id)
            refusal = _refusal(locked, run_id)
            if refusal is not None or locked is None:
                raise ReleaseRefusedError(run_id, refusal or "")
            run = locked.facts
            await source_publish_lock(session, run.source_id)
            if (refusal := await _newer_correction(session, run)) is not None:
                raise ReleaseRefusedError(run_id, refusal)
            await _raise_write_settings(session)

            changes = ChangeSummary(published_works=await published_works(session, run.source_id))
            publisher = Applier(session, run, changes)
            applied = True
            failure = await _apply_all(publisher, run_id)
            if failure is not None:
                raise PublishFailedError(run_id, failure)
            over = await over_first_batch(
                session, source_id=run.source_id, source_key=run.source_key, run_id=run_id
            )
            if over is not None:
                raise ReleaseRefusedError(run_id, over.reason)
            released = f"released by hand: {reason}" if reason else "released by hand"
            verdict = Verdict(
                RunVerdict.PUBLISHABLE, f"{released}; it was held: {locked.verdict_reason}"
            )
            written, finished_at = await _record(session, run, verdict, changes, publisher)
    except (PublishFailedError, ReleaseRefusedError):
        if applied:  # rolled back, but its entries are still in the list
            await _merge_pending_list(session_factory, source_key=run.source_key, run_id=run_id)
        raise

    outcome = PublishOutcome(
        run_id=run_id,
        source_key=run.source_key,
        verdict=verdict.verdict,
        reason=verdict.reason,
        published=True,
        changes=changes,
        events=written,
    )
    _count(outcome)
    from lawc.health import record_released  # not at the top: see publish_run

    record_released(outcome, finished_at=finished_at)
    await _merge_pending_list(session_factory, source_key=run.source_key, run_id=run_id)
    return outcome


# --- takedowns -------------------------------------------------------------------- #


async def takedown(
    session: AsyncSession,
    *,
    work_id: int | None = None,
    expression_id: int | None = None,
    note: str | None = None,
) -> bool:
    """Withdraw a work or an expression on request: a `takedown` tombstone, which no later
    sighting lifts (docs/pipeline.md §7).

    Runs in the caller's transaction, outside any run (`run_id` NULL). For a visible
    target it writes the tombstone and one `withdrawn` event. A target the source
    withdrew is taken over: its `source_withdrawn` tombstone becomes the takedown in
    place (`run_id` NULL, this note; `withdrawn_at` kept), so the next sighting cannot
    restore it. A version of a withdrawn work gets its own tombstone, which outlives a
    restore of the work. Neither emits an event: clients already got `withdrawn` for
    what is hidden, and a second one would tell them nothing.

    Returns False, and writes nothing, when the target is taken down already. Raises
    ValueError unless exactly one of `work_id` and `expression_id` is given, and
    LookupError for an id that does not exist.
    """
    expression: Expression | None = None
    if expression_id is not None and work_id is None:
        expression = await session.get(Expression, expression_id)
        if expression is None:
            msg = f"there is no expression with id {expression_id}"
            raise LookupError(msg)
        target_work_id = expression.work_id
    elif work_id is not None and expression_id is None:
        target_work_id = work_id
    else:
        msg = "give exactly one of work_id and expression_id"
        raise ValueError(msg)
    work = await session.get(Work, target_work_id)
    if work is None:
        msg = f"there is no work with id {target_work_id}"
        raise LookupError(msg)
    await source_publish_lock(session, work.source_id)

    target = (
        Tombstone.expression_id == expression_id
        if expression is not None
        else Tombstone.work_id == target_work_id
    )
    own = await session.scalar(select(Tombstone).where(target))
    if own is not None:
        if own.reason == TombstoneReason.TAKEDOWN:
            return False
        own.reason, own.run_id, own.note = TombstoneReason.TAKEDOWN, None, note
        await session.flush()
        return True

    session.add(
        Tombstone(
            work_id=None if expression is not None else target_work_id,
            expression_id=expression_id,
            reason=TombstoneReason.TAKEDOWN,
            note=note,
        )
    )
    await session.flush()
    work_hidden = expression is not None and (
        await session.scalar(select(Tombstone.id).where(Tombstone.work_id == target_work_id))
        is not None
    )
    if work_hidden:
        return True  # the work is hidden, and clients were told
    event = withdrawn_event(target_work_id, expression, TombstoneReason.TAKEDOWN, note)
    session.add(
        ChangeEvent(
            kind=event.kind,
            work_id=event.work_id,
            expression_id=event.expression_id,
            run_id=None,
            details=event.details,
        )
    )
    await session.flush()
    return True

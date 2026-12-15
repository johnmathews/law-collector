"""Applying a run's staged items to the published state: the rules of docs/pipeline.md §3
and §7.

`Applier` runs inside the publish transaction's savepoint (`lawc.pipeline.publish`). For
each staged document it finds or creates the work, then either creates an expression
(compared with its predecessor) or updates the existing one in place (metadata, or a
corrected text), and, when the document was applied, updates the work's fields and adds
its aliases. For each staged withdrawal it writes a tombstone. Nothing older than what
is published overwrites it: an older copy, a version tied with a newer one, and a
withdrawal the source has since contradicted are skipped and counted. It counts what it
does in a `ChangeSummary` and collects the change events the run would emit
(`PendingEvent`); it never writes an event itself.
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import delete, func, insert, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.collectors.base import Alias, NormalizedExpression, NormalizedWork
from lawc.db.models import (
    ChangeKind,
    Expression,
    ExpressionProvision,
    IdentifierAlias,
    Provision,
    ProvisionVersion,
    Tombstone,
    TombstoneReason,
    Work,
)
from lawc.db.repository import expression_not_tombstoned
from lawc.pipeline.align import AlignedProvision, ChangeOp, ProvisionItem, align, provision_items
from lawc.pipeline.staging import StagedDocument, StagedEntry, StagedWithdrawal
from lawc.pipeline.verdicts import ChangeSummary, RunFacts

log = logging.getLogger("lawc.pipeline")

MAX_REASON = 1000
"""The longest error text a verdict reason quotes."""


@dataclass
class PendingEvent:
    """A change event to append once the run is publishable."""

    kind: ChangeKind
    work_id: int
    expression_id: int | None = None
    previous_expression_id: int | None = None
    provision_id: int | None = None
    provision_version_id: int | None = None
    previous_provision_version_id: int | None = None
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _Linked:
    """A provision as an expression contains it: the item and the rows behind it."""

    item: ProvisionItem
    provision_id: int
    version_id: int


@dataclass(frozen=True, slots=True)
class _Fresh:
    """An expression this run made current in its language, and what that counted: what
    to undo when a version of the same date, new in the same run, turns out newer."""

    base_id: int | None  # the predecessor it was diffed against; None for an `added`
    new_work: bool  # its `added` event was the work's
    changed: bool  # counted in `changed`


class ApplyError(Exception):
    """A staged item that could not be applied; the message names it."""


def short_error(error: BaseException) -> str:
    text = f"{type(error).__name__}: {error}"
    return text if len(text) <= MAX_REASON else text[:MAX_REASON] + "..."


# --- applying staged items --------------------------------------------------------- #


def _expression_fields(expression: NormalizedExpression, raw_sha256: str) -> dict[str, Any]:
    """The `expression` columns a document sets, except the retrieval time."""
    return {
        "native_id": expression.native_id,
        "language": expression.language,
        "title": expression.title,
        "valid_from": expression.valid_from,
        "valid_to": expression.valid_to,
        "efficacy_from": expression.efficacy_from,
        "efficacy_to": expression.efficacy_to,
        "published_on": expression.published_on,
        "gazette_ref": expression.gazette_ref,
        "source_declared": expression.source_declared,
        "authoritative": expression.authoritative,
        "authentic_url": expression.authentic_url,
        "source_url": expression.source_url,
        "raw_sha256": raw_sha256,
        "source_format": expression.source_format,
        "schema_version": expression.schema_version,
        "source_metadata": dict(expression.metadata),
    }


class Applier:
    """Applies one run's staged items to the session, collecting changes and events."""

    def __init__(self, session: AsyncSession, run: RunFacts, changes: ChangeSummary) -> None:
        self.session = session
        self.run = run
        self.changes = changes
        self.events: list[PendingEvent] = []
        self._fresh: dict[int, _Fresh] = {}

    def _emit(self, event: PendingEvent) -> None:
        self.events.append(event)
        self.changes.events[event.kind.value] += 1

    async def apply(self, entry: StagedEntry) -> None:
        try:
            if isinstance(entry, StagedDocument):
                await self._document(entry)
            else:
                await self._withdrawal(entry)
        except Exception as error:
            msg = f"staged item {entry.item_id} ({entry.ref.native_id}): {short_error(error)}"
            raise ApplyError(msg) from error

    # -- lookups -- #

    async def _work(self, native_id: str) -> Work | None:
        return await self.session.scalar(
            select(Work).where(Work.source_id == self.run.source_id, Work.native_id == native_id)
        )

    async def _work_tombstoned(self, work_id: int) -> bool:
        found = await self.session.scalar(select(Tombstone.id).where(Tombstone.work_id == work_id))
        return found is not None

    async def _expression_tombstoned(self, expression_id: int) -> bool:
        found = await self.session.scalar(
            select(Tombstone.id).where(Tombstone.expression_id == expression_id)
        )
        return found is not None

    async def _find_expression(
        self, work_id: int, expression: NormalizedExpression
    ) -> Expression | None:
        query = select(Expression).where(
            Expression.work_id == work_id, Expression.language == expression.language
        )
        if expression.native_id is not None:
            query = query.where(Expression.native_id == expression.native_id)
        else:
            query = query.where(
                Expression.native_id.is_(None), Expression.valid_from == expression.valid_from
            )
        return await self.session.scalar(query.order_by(Expression.id).limit(1))

    async def _predecessor(
        self, work_id: int, expression: NormalizedExpression
    ) -> Expression | None:
        """The visible expression in the language that this version follows."""
        return await self.session.scalar(
            select(Expression)
            .where(
                Expression.work_id == work_id,
                Expression.language == expression.language,
                Expression.valid_from <= expression.valid_from,
                expression_not_tombstoned(Expression.id),
            )
            .order_by(
                Expression.valid_from.desc(), Expression.observed_at.desc(), Expression.id.desc()
            )
            .limit(1)
        )

    async def _has_later_version(self, work_id: int, expression: NormalizedExpression) -> bool:
        """Whether a visible expression in the language starts after this one."""
        found = await self.session.scalar(
            select(Expression.id)
            .where(
                Expression.work_id == work_id,
                Expression.language == expression.language,
                Expression.valid_from > expression.valid_from,
                expression_not_tombstoned(Expression.id),
            )
            .limit(1)
        )
        return found is not None

    async def _latest_retrieval(self, work_id: int) -> datetime | None:
        """When the work was last seen: the latest `retrieved_at` of its expressions."""
        latest: datetime | None = await self.session.scalar(
            select(func.max(Expression.retrieved_at)).where(Expression.work_id == work_id)
        )
        return latest

    async def _linked(self, expression_id: int) -> list[_Linked]:
        rows = await self.session.execute(
            select(
                Provision.path,
                ExpressionProvision.ordinal,
                ProvisionVersion.number,
                ProvisionVersion.heading,
                ProvisionVersion.text,
                ExpressionProvision.provision_id,
                ExpressionProvision.provision_version_id,
            )
            .join(Provision, Provision.id == ExpressionProvision.provision_id)
            .join(ProvisionVersion, ProvisionVersion.id == ExpressionProvision.provision_version_id)
            .where(ExpressionProvision.expression_id == expression_id)
            .order_by(ExpressionProvision.ordinal)
        )
        return [
            _Linked(
                item=ProvisionItem(
                    path=row.path,
                    ordinal=row.ordinal,
                    number=row.number,
                    heading=row.heading,
                    text=row.text,
                ),
                provision_id=row.provision_id,
                version_id=row.provision_version_id,
            )
            for row in rows
        ]

    # -- documents -- #

    async def _document(self, entry: StagedDocument) -> None:
        self.changes.documents += 1
        document = entry.document
        work = await self._work(document.work.native_id)
        if work is not None and await self._work_tombstoned(work.id):
            self.changes.skipped_withdrawn += 1
            return
        new_work = work is None
        if work is None:
            work = Work(
                source_id=self.run.source_id,
                jurisdiction=document.work.jurisdiction,
                native_id=document.work.native_id,
                type=document.work.type,
                source_metadata=dict(document.work.metadata),
            )
            self.session.add(work)
            await self.session.flush()
            self.changes.new_works += 1
            self.changes.mark_created(work.id)

        items = provision_items(document)
        existing = None if new_work else await self._find_expression(work.id, document.expression)
        if existing is None:
            applied = await self._new_expression(entry, work.id, items, new_work=new_work)
        else:
            applied = await self._existing_expression(entry, existing, items)
        if not applied:  # stale, or withdrawn: it changes nothing, the work included
            return
        if not new_work:
            # The work's own fields follow the latest observation of any of its versions.
            latest = await self._latest_retrieval(work.id)
            if latest is None or document.expression.retrieved_at >= latest:
                _update_work(work, document.work)
        await self._aliases(work.id, document.work.aliases)

    async def _aliases(self, work_id: int, aliases: tuple[Alias, ...]) -> None:
        if not aliases:
            return
        pairs = [(alias.scheme, alias.value) for alias in aliases]
        rows = await self.session.execute(
            select(IdentifierAlias.scheme, IdentifierAlias.value, IdentifierAlias.work_id).where(
                tuple_(IdentifierAlias.scheme, IdentifierAlias.value).in_(pairs)
            )
        )
        held = {(row.scheme, row.value): row.work_id for row in rows}
        for scheme, value in pairs:
            owner = held.get((scheme, value))
            if owner is None:
                self.session.add(IdentifierAlias(work_id=work_id, scheme=scheme, value=value))
            elif owner != work_id:
                self.changes.alias_conflicts += 1
                log.warning(
                    "alias %s:%s already names work %d; not added to work %d",
                    scheme,
                    value,
                    owner,
                    work_id,
                    extra={"run_id": self.run.id, "source": self.run.source_key},
                )
        await self.session.flush()

    async def _new_expression(
        self, entry: StagedDocument, work_id: int, items: list[ProvisionItem], *, new_work: bool
    ) -> bool:
        """Insert a new expression; False when it is stale and was skipped."""
        normalized = entry.document.expression
        # A version older than one already visible (a backfill, a mass re-ingestion) is
        # history: the feed reports changes to current text, and a diff against the
        # version before it would report changes a later version already superseded.
        historical = not new_work and await self._has_later_version(work_id, normalized)
        predecessor = await self._predecessor(work_id, normalized)
        if (
            not historical
            and predecessor is not None
            and predecessor.valid_from == normalized.valid_from
        ):
            sibling = self._fresh.get(predecessor.id)
            if sibling is not None:
                # Two versions of one date, both new in this run. The newer (retrieved
                # later; on a tie, staged later) is current and is diffed against what
                # was current before the run; the older is history.
                if normalized.retrieved_at < predecessor.retrieved_at:
                    historical = True
                else:
                    predecessor = await self._demote(predecessor, sibling)
                    new_work = new_work or (predecessor is None and sibling.new_work)
            elif predecessor.retrieved_at > normalized.retrieved_at:
                # A version with the same start was seen after this copy was retrieved:
                # this one is outdated, and diffing it against the newer one would run
                # backwards.
                self.changes.stale += 1
                return False
        expression = Expression(
            work_id=work_id,
            **_expression_fields(normalized, entry.raw_sha256),
            retrieved_at=normalized.retrieved_at,
            observed_at=normalized.retrieved_at,
            run_id=self.run.id,
        )
        self.session.add(expression)
        await self.session.flush()

        old = await self._linked(predecessor.id) if predecessor is not None else []
        ops = align([linked.item for linked in old], items)
        new_ids = await self._link(expression, items, ops, old)

        if historical:
            self.changes.historical += 1  # stored, as-of reads serve it; no event
            return True
        if predecessor is None:
            if not new_work:
                self.changes.new_expressions += 1
            self._fresh[expression.id] = _Fresh(base_id=None, new_work=new_work, changed=False)
            self._emit(
                PendingEvent(
                    kind=ChangeKind.ADDED,
                    work_id=work_id,
                    expression_id=expression.id,
                    details={
                        "scope": "work" if new_work else "expression",
                        "language": expression.language,
                        "valid_from": expression.valid_from.isoformat(),
                        "expression_native_id": expression.native_id,
                        "provisions": len(items),
                    },
                )
            )
            return True
        self.changes.new_versions += 1
        changed = any(op.op is not ChangeOp.UNCHANGED for op in ops)
        self._fresh[expression.id] = _Fresh(base_id=predecessor.id, new_work=False, changed=changed)
        if changed:
            self.changes.changed += 1
            self.changes.mark_changed(work_id)
            self._provision_events(ops, old, new_ids, expression, predecessor.id, correction=False)
        return True

    async def _demote(self, current: Expression, fresh: _Fresh) -> Expression | None:
        """Make `current`, which this run made current, history: drop its pending events
        and counts. Returns the expression it was diffed against (None for an `added`)."""
        del self._fresh[current.id]
        kept: list[PendingEvent] = []
        for event in self.events:
            if event.expression_id == current.id and event.kind is not ChangeKind.WITHDRAWN:
                self.changes.events[event.kind.value] -= 1
            else:
                kept.append(event)
        self.events = kept
        self.changes.events = +self.changes.events  # drop the kinds now at zero
        if fresh.base_id is None:
            if not fresh.new_work:
                self.changes.new_expressions -= 1
        else:
            self.changes.new_versions -= 1
            if fresh.changed:
                self.changes.changed -= 1
        if not any(event.work_id == current.work_id for event in self.events):
            self.changes.changed_work_ids.discard(current.work_id)
        self.changes.historical += 1
        if fresh.base_id is None:
            return None
        return await self.session.get(Expression, fresh.base_id)

    async def _existing_expression(
        self, entry: StagedDocument, existing: Expression, items: list[ProvisionItem]
    ) -> bool:
        """Update an expression in place; False when the copy is withdrawn or stale."""
        normalized = entry.document.expression
        if await self._expression_tombstoned(existing.id):
            self.changes.skipped_withdrawn += 1
            return False
        if normalized.retrieved_at < existing.retrieved_at:
            self.changes.stale += 1  # an older copy than the one published
            return False
        old = await self._linked(existing.id)
        ops = align([linked.item for linked in old], items)
        text_changed = any(op.op is not ChangeOp.UNCHANGED for op in ops)
        reordered = [linked.item.path for linked in old] != [item.path for item in items]
        fields = _expression_fields(normalized, entry.raw_sha256)
        metadata_changed = any(getattr(existing, name) != value for name, value in fields.items())
        if not (text_changed or reordered or metadata_changed):
            self.changes.unchanged += 1
            if normalized.retrieved_at > existing.retrieved_at:
                # The same bytes, seen again: record the later observation, nothing else.
                existing.retrieved_at = normalized.retrieved_at
                existing.run_id = self.run.id
                await self.session.flush()
            return True

        for name, value in fields.items():
            setattr(existing, name, value)
        existing.retrieved_at = normalized.retrieved_at
        existing.run_id = self.run.id
        await self.session.flush()
        if not (text_changed or reordered):
            self.changes.metadata_updates += 1
            return True
        await self.session.execute(
            delete(ExpressionProvision).where(ExpressionProvision.expression_id == existing.id)
        )
        new_ids = await self._link(existing, items, ops, old)
        if not text_changed:  # the same provisions, in another order
            self.changes.metadata_updates += 1
            return True
        self.changes.corrections += 1
        self.changes.changed += 1
        self.changes.mark_changed(existing.work_id)
        self._provision_events(ops, old, new_ids, existing, existing.id, correction=True)
        return True

    async def _link(
        self,
        expression: Expression,
        items: list[ProvisionItem],
        ops: list[AlignedProvision],
        old: list[_Linked],
    ) -> dict[str, tuple[int, int]]:
        """Get or create each item's provision and version, and link them to `expression`.

        Returns (provision id, version id) by path.
        """
        if not items:
            return {}
        work_id, language = expression.work_id, expression.language
        paths = [item.path for item in items]
        provisions: dict[str, int] = {
            row.path: row.id
            for row in await self.session.execute(
                select(Provision.path, Provision.id).where(
                    Provision.work_id == work_id, Provision.path.in_(paths)
                )
            )
        }
        created = [
            Provision(work_id=work_id, path=path) for path in paths if path not in provisions
        ]
        if created:
            self.session.add_all(created)
            await self.session.flush()
            provisions.update((provision.path, provision.id) for provision in created)

        keys = [(provisions[item.path], item.full_hash) for item in items]
        versions: dict[tuple[int, str], int] = {
            (row.provision_id, row.text_sha256): row.id
            for row in await self.session.execute(
                select(
                    ProvisionVersion.provision_id, ProvisionVersion.text_sha256, ProvisionVersion.id
                ).where(
                    ProvisionVersion.language == language,
                    tuple_(ProvisionVersion.provision_id, ProvisionVersion.text_sha256).in_(keys),
                )
            )
        }
        old_by_path = {linked.item.path: linked for linked in old}
        op_by_path = {op.new.path: op for op in ops if op.new is not None}
        fresh: list[tuple[tuple[int, str], ProvisionVersion]] = []
        for item, key in zip(items, keys, strict=True):
            if key in versions:
                continue
            previous = op_by_path[item.path].old
            fresh.append(
                (
                    key,
                    ProvisionVersion(
                        provision_id=key[0],
                        language=language,
                        text_sha256=item.full_hash,
                        number=item.number,
                        heading=item.heading,
                        text=item.text,
                        predecessor_id=(
                            old_by_path[previous.path].version_id if previous is not None else None
                        ),
                        run_id=self.run.id,
                    ),
                )
            )
        if fresh:
            self.session.add_all(version for _, version in fresh)
            await self.session.flush()
            versions.update((key, version.id) for key, version in fresh)

        await self.session.execute(
            insert(ExpressionProvision),
            [
                {
                    "expression_id": expression.id,
                    "provision_id": key[0],
                    "provision_version_id": versions[key],
                    "work_id": work_id,
                    "language": language,
                    "ordinal": item.ordinal,
                }
                for item, key in zip(items, keys, strict=True)
            ],
        )
        return {item.path: (key[0], versions[key]) for item, key in zip(items, keys, strict=True)}

    def _provision_events(
        self,
        ops: list[AlignedProvision],
        old: list[_Linked],
        new_ids: dict[str, tuple[int, int]],
        expression: Expression,
        previous_expression_id: int,
        *,
        correction: bool,
    ) -> None:
        old_by_path = {linked.item.path: linked for linked in old}
        common = {
            "scope": "provision",
            "language": expression.language,
            "valid_from": expression.valid_from.isoformat(),
            "expression_native_id": expression.native_id,
            "correction": correction,
        }
        for op in ops:
            if op.op is ChangeOp.UNCHANGED:
                continue
            previous = old_by_path[op.old.path] if op.old is not None else None
            if op.new is None:  # removed
                if previous is None or op.old is None:  # pragma: no cover - align sets old
                    msg = "a removed provision needs the version it removes"
                    raise ValueError(msg)
                self._emit(
                    PendingEvent(
                        kind=ChangeKind.REMOVED,
                        work_id=expression.work_id,
                        expression_id=expression.id,
                        previous_expression_id=previous_expression_id,
                        provision_id=previous.provision_id,
                        previous_provision_version_id=previous.version_id,
                        details={**common, "path": op.old.path, "number": op.old.number},
                    )
                )
                continue
            provision_id, version_id = new_ids[op.new.path]
            details: dict[str, Any] = {**common, "path": op.new.path, "number": op.new.number}
            if op.old is not None:
                details["previous_path"] = op.old.path
                details["previous_number"] = op.old.number
            if op.op is ChangeOp.RENUMBERED:
                details["text_changed"] = op.text_changed
                details["similarity"] = round(op.similarity or 0.0, 4)
            self._emit(
                PendingEvent(
                    kind=ChangeKind(op.op.value),
                    work_id=expression.work_id,
                    expression_id=expression.id,
                    previous_expression_id=previous_expression_id,
                    provision_id=provision_id,
                    provision_version_id=version_id,
                    previous_provision_version_id=(
                        previous.version_id if previous is not None else None
                    ),
                    details=details,
                )
            )

    # -- withdrawals -- #

    async def _withdrawal(self, entry: StagedWithdrawal) -> None:
        self.changes.withdrawals += 1
        ref = entry.ref
        work = await self._work(ref.native_id)
        if work is None:
            self.changes.unknown_withdrawals += 1
            return
        if await self._work_tombstoned(work.id):
            self.changes.already_withdrawn += 1
            return
        if ref.expression_native_id is None and ref.language is None:
            visible = await self.session.scalars(
                select(Expression).where(
                    Expression.work_id == work.id, expression_not_tombstoned(Expression.id)
                )
            )
            if self._superseded(entry, list(visible)):
                return
            self.session.add(
                Tombstone(
                    work_id=work.id,
                    reason=TombstoneReason.SOURCE_WITHDRAWN,
                    note=ref.note,
                    run_id=self.run.id,
                )
            )
            await self.session.flush()
            self.changes.withdrawn += 1
            self.changes.mark_changed(work.id)
            self._emit(withdrawn_event(work.id, None, TombstoneReason.SOURCE_WITHDRAWN, ref.note))
            return

        query = select(Expression).where(Expression.work_id == work.id)
        if ref.expression_native_id is not None:
            query = query.where(Expression.native_id == ref.expression_native_id)
        if ref.language is not None:
            query = query.where(Expression.language == ref.language)
        expressions = list((await self.session.scalars(query.order_by(Expression.id))).all())
        if not expressions:
            self.changes.unknown_withdrawals += 1
            return
        fresh = [e for e in expressions if not await self._expression_tombstoned(e.id)]
        if not fresh:
            self.changes.already_withdrawn += 1
            return
        if self._superseded(entry, fresh):
            return
        for expression in fresh:
            self.session.add(
                Tombstone(
                    expression_id=expression.id,
                    reason=TombstoneReason.SOURCE_WITHDRAWN,
                    note=ref.note,
                    run_id=self.run.id,
                )
            )
            self._emit(
                withdrawn_event(work.id, expression, TombstoneReason.SOURCE_WITHDRAWN, ref.note)
            )
        await self.session.flush()
        self.changes.withdrawn += 1
        self.changes.mark_changed(work.id)

    def _superseded(self, entry: StagedWithdrawal, targets: list[Expression]) -> bool:
        """True, counted and logged, when the source served a target again after it
        withdrew it: a target retrieved after the withdrawal was staged."""
        newer = [e for e in targets if e.retrieved_at > entry.staged_at]
        if not newer:
            return False
        self.changes.superseded_withdrawals += 1
        log.info(
            "withdrawal of %s skipped: the source served it again at %s, after it was "
            "withdrawn at %s",
            entry.ref.native_id,
            max(e.retrieved_at for e in newer).isoformat(),
            entry.staged_at.isoformat(),
            extra={"run_id": self.run.id, "source": self.run.source_key},
        )
        return True


def _update_work(work: Work, normalized: NormalizedWork) -> None:
    """A work's own fields follow the latest document, in place and without an event."""
    work.jurisdiction = normalized.jurisdiction
    work.type = normalized.type
    if normalized.metadata:
        work.source_metadata = dict(normalized.metadata)


def withdrawn_event(
    work_id: int, expression: Expression | None, reason: TombstoneReason, note: str | None
) -> PendingEvent:
    details: dict[str, Any] = {
        "scope": "work" if expression is None else "expression",
        "reason": reason.value,
        "note": note,
    }
    if expression is not None:
        details["language"] = expression.language
        details["valid_from"] = expression.valid_from.isoformat()
    return PendingEvent(
        kind=ChangeKind.WITHDRAWN,
        work_id=work_id,
        expression_id=expression.id if expression is not None else None,
        details=details,
    )

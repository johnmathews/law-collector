"""Applying a run's staged items to the published state: the rules of docs/pipeline.md §3
and §7.

`Applier` runs inside the publish transaction's savepoint (`lawc.pipeline.publish`). For
each staged document it finds or creates the work, then either creates an expression
(compared with its predecessor) or updates the existing one in place (metadata, or a
corrected text), and, when the document was applied as current text, updates the work's
fields and adds its aliases. For each staged withdrawal it writes a tombstone. Nothing
older than what is published overwrites it: an older copy, a version tied with a newer
one, and a withdrawal the source has since contradicted are skipped and counted; a
version older than one in force on the run's date is history. A document retrieved
after the source withdrew its work restores the work (docs/pipeline.md §7); a takedown
is never lifted. A run's new versions of one work give the same result in any staged
order: as if applied by start date, then retrieval time. It counts what it does in a
`ChangeSummary` and collects the change events the run would emit (`PendingEvent`); it
never writes an event itself.
"""

import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import Enum, auto
from functools import cache
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, insert, or_, select, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession

import lawc.collectors
from lawc.collectors.base import (
    DELETED_KEY,
    INTEGRITY_KEY,
    KEEPABLE,
    TEXT,
    Alias,
    NormalizedDocument,
    NormalizedExpression,
    ReadAgain,
)
from lawc.collectors.source_config import load_source_config
from lawc.db.models import (
    ChangeKind,
    Expression,
    ExpressionProvision,
    IdentifierAlias,
    Provision,
    ProvisionVersion,
    Run,
    Tombstone,
    TombstoneReason,
    Work,
)
from lawc.db.models.staging import StagedItem, StagedItemKind
from lawc.db.repository import expression_not_tombstoned
from lawc.pipeline.align import (
    AlignedProvision,
    ChangeOp,
    ProvisionFacts,
    ProvisionItem,
    align,
    provision_items,
)
from lawc.pipeline.classify import ChangeClass, classify
from lawc.pipeline.effects import store_effects
from lawc.pipeline.first_seen import IN_ORDER, OURS, SEEN, has_content, next_id, version_of
from lawc.pipeline.read_again import only_the_reader, text_of
from lawc.pipeline.staging import StagedDocument, StagedEntry, StagedWithdrawal
from lawc.pipeline.verdicts import CORRECTS, ChangeSummary, RunFacts
from lawc.runs.copies import READ_COPIES
from lawc.vocabulary import VersionState

log = logging.getLogger("lawc.pipeline")

MAX_REASON = 1000
"""The longest error text a verdict reason quotes."""

COLLECTORS_DIR = Path(lawc.collectors.__file__).resolve().parent
UTC_ZONE = ZoneInfo("UTC")


@cache
def source_zone(source_key: str) -> ZoneInfo:
    """The time zone a source's dates are read in: its schedule's (`source.toml`).

    A source outside `lawc.collectors` (a test-only one) is read in UTC.
    """
    path = COLLECTORS_DIR / source_key / "source.toml"
    if not path.is_file():
        return UTC_ZONE
    return ZoneInfo(load_source_config(path).schedule.timezone)


def run_date(started_at: datetime, zone: ZoneInfo) -> date:
    """The run's date: the day it started, in the source's time zone."""
    return started_at.astimezone(zone).date()


@dataclass(slots=True)
class PendingEvent:
    """A change event to append once the run is publishable.

    The applier keeps these in memory until the verdict, so they hold ids and a small
    `details` dict, never provision text (docs/pipeline.md §1.1)."""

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
    changed: bool  # counted in `changed`: its text, or its state


class _Applied(Enum):
    """What applying a document did."""

    SKIPPED = auto()  # stale, or withdrawn: it changes nothing, the work included
    HISTORY = auto()  # stored for as-of reads; no event, and the work keeps its fields
    CURRENT = auto()


class _Lifted(Enum):
    """What `Applier._restore` did with a tombstoned work's withdrawal."""

    REFUSED = auto()  # nothing lifted: the document is skipped
    LIFTED = auto()  # this run's own withdrawal, taken back: no announcement
    RESTORED = auto()  # hidden before the run: announce it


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
        # A list, as the database gives it: a tuple would differ from it at each reading.
        "extent": _listed(expression.extent),
        "source_changed_on": expression.source_changed_on,
        "state": expression.state,
        "state_since": expression.state_since,
        "page_url": expression.page_url,
    }


def _listed(codes: tuple[str, ...] | None) -> list[str] | None:
    return None if codes is None else list(codes)


_OF_THE_FILE = ("raw_sha256", "source_format", "schema_version", "source_url")
"""The columns that say which file an expression's text was read from."""
_START = frozenset({"expression.valid_from", "expression.source_declared"})


def _known(ours: Any, theirs: Any) -> Any:
    """The value of a field that the source left out, or gave in part: ours. Titles and other
    maps are joined, the new value first; so are lists."""
    if ours is None:
        return theirs
    if isinstance(ours, dict) and isinstance(theirs, dict):
        return ours | theirs
    if isinstance(ours, list) and isinstance(theirs, list):
        more = [value for value in ours if value not in theirs]
        return sorted([*theirs, *more], key=str) if more else theirs
    return ours


def _keep(
    fields: dict[str, Any], published: Mapping[str, Any], unstated: Iterable[str], owner: str
) -> list[str]:
    """Put the published value back in `fields` for each unstated name of `owner` (such as
    `work.metadata.`). Returns the names where that made a difference."""
    kept = []
    for name in unstated:
        key = name.removeprefix(owner)
        if key == name or "." in key:
            continue
        value = _known(published.get(key), fields.get(key))
        if value != fields.get(key):
            fields[key] = value
            kept.append(name)
    return kept


def _lost(published: Mapping[str, Any], fields: Mapping[str, Any], owner: str) -> list[str]:
    """The names of the metadata fields that lose a published value to the new one."""
    lost = []
    for key, old in published.items():
        new = fields.get(key)
        if key == INTEGRITY_KEY:  # about a download, not about the law
            continue
        if isinstance(old, list) and isinstance(new, list):
            gone = any(value not in new for value in old)
        else:
            gone = new is None and old not in (None, "", [], {})
        if gone:
            lost.append(owner + key)
    return lost


class Applier:
    """Applies one run's staged items to the session, collecting changes and events."""

    def __init__(self, session: AsyncSession, run: RunFacts, changes: ChangeSummary) -> None:
        self.session = session
        self.run = run
        self.changes = changes
        self.events: list[PendingEvent] = []
        # The id of each version that publishing named, by the source's own id and the file.
        self.published_as: dict[tuple[str, str], str] = {}
        self._fresh: dict[int, _Fresh] = {}
        self._created: set[int] = set()  # the expressions this run inserted
        self._created_in: set[tuple[int, str]] = set()  # and their (work, language)
        self._as_of: date | None = None

    def _emit(self, event: PendingEvent) -> None:
        self.events.append(event)
        self.changes.events[event.kind.value] += 1

    async def apply(self, entry: StagedEntry) -> None:
        """Apply one staged item and flush its rows, so nothing of it waits in the session
        for a later item (publishing streams the items: docs/pipeline.md §1.1).

        Between items the applier keeps only ids (`_fresh`, `_created`, `_created_in`),
        the run's date, the counts and the pending events: no ORM object."""
        try:
            if isinstance(entry, StagedDocument):
                await self._document(entry)
            else:
                await self._withdrawal(entry)
            await self.session.flush()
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
        if expression.first_seen:
            return await self._find_first_seen(work_id, expression)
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

    async def _find_first_seen(
        self, work_id: int, expression: NormalizedExpression
    ) -> Expression | None:
        """The version that a reading of the current text belongs to. A text that was taken down
        and comes back belongs to the version that was: it is not published as a new one."""
        versions = (
            await self.session.execute(
                select(*SEEN)
                .where(Expression.work_id == work_id, Expression.language == expression.language)
                .order_by(*IN_ORDER)
            )
        ).all()
        if (version := version_of(versions, expression)) is not None:
            return await self.session.get(Expression, version.id)
        return await self._taken_down(work_id, expression)

    async def _taken_down(
        self, work_id: int, expression: NormalizedExpression
    ) -> Expression | None:
        """A version with this content that was taken down, and not by the source."""
        hidden = await self.session.scalars(
            select(Expression)
            .join(Tombstone, Tombstone.expression_id == Expression.id)
            .where(
                Expression.work_id == work_id,
                Expression.language == expression.language,
                Tombstone.reason != TombstoneReason.SOURCE_WITHDRAWN,
            )
            .order_by(Expression.id)
        )
        same = (row for row in hidden if has_content(row.native_id, expression.native_id))
        return next(same, None)

    async def _dates_of_first_seen(
        self, work_id: int, expression: NormalizedExpression
    ) -> dict[str, Any]:
        """The id and the end of a new version of a source that publishes only its current text:
        it ends when the next one starts. The versions before it end when it starts."""
        here = (Expression.work_id == work_id, Expression.language == expression.language)
        start = expression.valid_from
        taken = await self.session.scalars(select(Expression.native_id).where(*here))
        end = await self.session.scalar(
            select(func.min(Expression.valid_from)).where(*here, Expression.valid_from > start)
        )
        await self._end_before(work_id, expression)
        return {"native_id": next_id(str(expression.native_id), taken), "valid_to": end}

    def _note_name(
        self, normalized: NormalizedExpression, raw_sha256: str, version: Expression
    ) -> None:
        """Remember the id that this text is published under, if it is not the source's own. An
        outdated copy can belong to a version with another text: that is not its id."""
        own, published = normalized.native_id, version.native_id
        if normalized.first_seen and published != own and has_content(published, own):
            self.published_as[str(own), raw_sha256] = str(published)

    async def _end_before(
        self, work_id: int, expression: NormalizedExpression, *, read: int | None = None
    ) -> None:
        """End each earlier version on the day of this reading, but not the one that was `read`:
        the source shows another text. Their `run_id` stays, as this run did not read them."""
        start = expression.valid_from
        await self.session.execute(
            update(Expression)
            .where(
                Expression.work_id == work_id,
                Expression.language == expression.language,
                Expression.valid_from < start,
                Expression.id.is_distinct_from(read),
                or_(Expression.valid_to.is_(None), Expression.valid_to > start),
            )
            .values(valid_to=start)
        )

    async def _came_back(
        self, work: Work, existing: Expression, expression: NormalizedExpression
    ) -> bool:
        """Whether the source withdrew this version and shows its text again since. That is a new
        version, and the old one stays withdrawn."""
        withdrawn = await self.session.scalar(
            select(Tombstone).where(
                Tombstone.expression_id == existing.id,
                Tombstone.reason == TombstoneReason.SOURCE_WITHDRAWN,
            )
        )
        if withdrawn is None:
            return False
        return expression.retrieved_at > await self._withdrawn_since(withdrawn, work.native_id)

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

    async def _run_date(self) -> date:
        """The run's date in the source's time zone, read once from the run's start. A run that
        reads a daily copy has the copy's day: that is when its texts were in force."""
        if self._as_of is None and (reading := self.run.stats.get(READ_COPIES)):
            self._as_of = date.fromisoformat(reading["day"])
        if self._as_of is None:
            started_at = await self.session.scalar(
                select(Run.started_at).where(Run.id == self.run.id)
            )
            if started_at is None:  # pragma: no cover - publish locked the run's row
                msg = f"run {self.run.id} has no start time"
                raise ApplyError(msg)
            self._as_of = run_date(started_at, source_zone(self.run.source_key))
        return self._as_of

    async def _superseded_in_force(self, work_id: int, expression: NormalizedExpression) -> bool:
        """Whether a visible expression in the language starts after this one and is in
        force on the run's date. Versions this run inserted do not count: applied by
        start date, they would come after this one. A `first_seen` version starts when it is
        read, so the source has moved on when there is a later one, whatever the date of a run
        that waited, and also when that one is hidden."""
        query = select(Expression.id).where(
            Expression.work_id == work_id,
            Expression.language == expression.language,
            Expression.valid_from > expression.valid_from,
        )
        if not expression.first_seen:
            in_force = Expression.valid_from <= await self._run_date()
            query = query.where(in_force, expression_not_tombstoned(Expression.id))
        later = await self.session.scalars(query)
        return any(found not in self._created for found in later)

    async def _base_of(self, later: Expression) -> int | None:
        """What `later`, new in this run, follows now: as `_predecessor`, without the
        versions of its own date that this run inserted (itself, and those it replaced)."""
        candidates = await self.session.execute(
            select(Expression.id, Expression.valid_from)
            .where(
                Expression.work_id == later.work_id,
                Expression.language == later.language,
                Expression.valid_from <= later.valid_from,
                expression_not_tombstoned(Expression.id),
            )
            .order_by(
                Expression.valid_from.desc(), Expression.observed_at.desc(), Expression.id.desc()
            )
        )
        for found, valid_from in candidates:
            if not (valid_from == later.valid_from and found in self._created):
                return int(found)
        return None  # pragma: no cover - the caller's expression is always a candidate

    async def _later_fresh(self, expression: Expression) -> list[Expression]:
        """The versions this run made current in the language that start after
        `expression`, by start date (one per date: the others of a date are history)."""
        later = await self.session.scalars(
            select(Expression)
            .where(
                Expression.work_id == expression.work_id,
                Expression.language == expression.language,
                Expression.valid_from > expression.valid_from,
                expression_not_tombstoned(Expression.id),
            )
            .order_by(Expression.valid_from, Expression.id)
        )
        return [found for found in later if found.id in self._fresh]

    def _events_after(self, later: list[Expression]) -> None:
        """Move the pending events of `later` to the end, by start date: where applying
        by start date would have put them."""
        rank = {expression.id: index for index, expression in enumerate(later)}
        # A restored work's `added` stays first: it announces the work, not a version.
        moved = [e for e in self.events if e.expression_id in rank and not _restores(e)]
        if not moved:
            return
        kept = [e for e in self.events if e.expression_id not in rank or _restores(e)]
        moved.sort(key=lambda event: rank[event.expression_id or 0])  # stable
        self.events = kept + moved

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
                ExpressionProvision.kind,
                ExpressionProvision.extent,
                ExpressionProvision.source_changed_on,
                ExpressionProvision.state,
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
                    facts=ProvisionFacts(
                        kind=row.kind,
                        extent=None if row.extent is None else tuple(row.extent),
                        source_changed_on=row.source_changed_on,
                        state=row.state,
                    ),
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
        restored = False
        if work is not None:
            tombstone = await self.session.scalar(
                select(Tombstone).where(Tombstone.work_id == work.id)
            )
            if tombstone is not None:
                lifted = await self._restore(work, tombstone, document.expression)
                if lifted is _Lifted.REFUSED:
                    self.changes.skipped_withdrawn += 1
                    return
                restored = lifted is _Lifted.RESTORED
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
        # Before the text, which can be skipped: the list of amendments has a date of its own.
        await store_effects(self.session, self.run, work.id, entry, self.changes)

        items = provision_items(document)
        start = len(self.events)
        existing = None if new_work else await self._find_expression(work.id, document.expression)
        seen = document.expression
        if existing is not None and seen.first_seen and await self._came_back(work, existing, seen):
            existing = await self._taken_down(work.id, seen)
        if existing is not None:
            self._note_name(seen, entry.raw_sha256, existing)
        if existing is None:
            applied = await self._new_expression(entry, work.id, items, new_work=new_work)
        elif await self._existing_expression(entry, existing, items):
            applied = _Applied.CURRENT
        else:
            applied = _Applied.SKIPPED
        if applied is _Applied.SKIPPED:
            if restored:  # pragma: no cover - _restore admits only copies newer than all
                msg = f"work {work.native_id} was restored, but its document was skipped"
                raise ApplyError(msg)
            return
        if restored:
            await self._announce_restore(work.id, document.expression, start)
        if applied is _Applied.CURRENT and not new_work:
            # The work's own fields follow the latest observation of any of its versions.
            latest = await self._latest_retrieval(work.id)
            if latest is None or document.expression.retrieved_at >= latest:
                self._update_work(work, document)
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
    ) -> _Applied:
        """Insert a new expression, as current text or as history; skip a stale one."""
        normalized = entry.document.expression
        # A version older than one in force on the run's date (a backfill, a mass
        # re-ingestion) is history: the feed reports changes to current text, and a diff
        # against the version before it would report changes a later version already
        # superseded. A later version not yet in force does not count: a change due in
        # days is news.
        historical = not new_work and await self._superseded_in_force(work_id, normalized)
        predecessor = await self._predecessor(work_id, normalized)
        demoted: int | None = None  # a same-date version of this run this one replaces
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
                    demoted = predecessor.id
                    predecessor = await self._demote(predecessor, sibling)
                    new_work = new_work or (predecessor is None and sibling.new_work)
            elif predecessor.retrieved_at > normalized.retrieved_at:
                # A version with the same start was seen after this copy was retrieved:
                # this one is outdated, and diffing it against the newer one would run
                # backwards.
                self.changes.stale += 1
                return _Applied.SKIPPED
        earlier_in_run = (work_id, normalized.language) in self._created_in
        fields = _expression_fields(normalized, entry.raw_sha256)
        if normalized.first_seen:
            fields |= await self._dates_of_first_seen(work_id, normalized)
        expression = Expression(
            work_id=work_id,
            **fields,
            retrieved_at=normalized.retrieved_at,
            observed_at=normalized.retrieved_at,
            run_id=self.run.id,
        )
        self.session.add(expression)
        await self.session.flush()
        self._note_name(normalized, entry.raw_sha256, expression)
        self._created.add(expression.id)
        self._created_in.add((work_id, expression.language))

        old = await self._linked(predecessor.id) if predecessor is not None else []
        ops = align([linked.item for linked in old], items)
        new_ids = await self._link(expression, items, ops, old)

        if historical:
            self.changes.historical += 1  # stored, as-of reads serve it; no event
            return _Applied.HISTORY
        # A later version new in this run, staged before this one, was diffed against
        # what preceded this one. Take back its events, announce this one, then diff the
        # later one against this one: the result of applying them by start date.
        later = await self._later_fresh(expression) if earlier_in_run else []
        follower = None
        for candidate in later:
            if await self._base_of(candidate) == expression.id:
                follower = candidate
                break
        if follower is not None:
            following = self._fresh[follower.id]
            self._retract(follower, following)
            new_work = new_work or (following.base_id is None and following.new_work)
        again = entry.document.before
        if again is not None and (
            predecessor is None
            or again.expression_id != predecessor.id
            or again.text != text_of(linked.item for linked in old)
        ):
            again = None  # it follows another version by now, or that one was corrected
        self._announce(expression, predecessor, ops, old, new_ids, new_work=new_work, again=again)
        if follower is not None:
            linked = await self._linked(follower.id)
            base = await self._linked(expression.id)
            self._announce(
                follower,
                expression,
                align([item.item for item in base], [item.item for item in linked]),
                base,
                {item.item.path: (item.provision_id, item.version_id) for item in linked},
                new_work=False,
            )
        if demoted is not None:
            await self._repoint_restore(demoted, expression)
        self._events_after(later)
        return _Applied.CURRENT

    def _announce(
        self,
        expression: Expression,
        predecessor: Expression | None,
        ops: list[AlignedProvision],
        old: list[_Linked],
        new_ids: dict[str, tuple[int, int]],
        *,
        new_work: bool,
        again: ReadAgain | None = None,
    ) -> None:
        """Count `expression` as current text and emit its events: `added` without a
        predecessor, else one per provision that differs from it. A difference that
        is not the law's, as `again` tells, is a correction."""
        work_id = expression.work_id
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
                        **_about(expression),
                        "provisions": len(new_ids),
                    },
                )
            )
            return
        self.changes.new_versions += 1

        def correction(op: AlignedProvision) -> bool:
            return again is not None and only_the_reader(op, again)

        text_changed = any(op.op is not ChangeOp.UNCHANGED for op in ops)
        if text_changed:
            self._provision_events(ops, old, new_ids, expression, predecessor.id, correction)
        same_file = expression.raw_sha256 == predecessor.raw_sha256
        state_told = self._state_event(
            expression, predecessor.id, predecessor.state, same_file=same_file
        )
        changed = text_changed or state_told
        self._fresh[expression.id] = _Fresh(base_id=predecessor.id, new_work=False, changed=changed)
        if changed:
            self.changes.changed += 1
            self.changes.mark_changed(work_id)

    def _state_event(
        self,
        expression: Expression,
        previous_expression_id: int,
        before: VersionState | None,
        *,
        same_file: bool,
    ) -> bool:
        """Tell that the source gave the text another mark, or took it away. Not when only our
        reader changed: the file is the same one, or the run corrects what is published."""
        if expression.state == before or same_file or CORRECTS in self.run.stats:
            return False
        self._emit(
            PendingEvent(
                kind=ChangeKind.STATE_CHANGED,
                work_id=expression.work_id,
                expression_id=expression.id,
                previous_expression_id=previous_expression_id,
                details={
                    "scope": "expression",
                    **_about(expression),
                    "state_before": before,
                    "state_after": expression.state,
                },
            )
        )
        return True

    async def _demote(self, current: Expression, fresh: _Fresh) -> Expression | None:
        """Make `current`, which this run made current, history: drop its pending events
        and counts. Returns the expression it was diffed against (None for an `added`)."""
        self._retract(current, fresh)
        self.changes.historical += 1
        if fresh.base_id is None:
            return None
        return await self.session.get(Expression, fresh.base_id)

    def _retract(self, current: Expression, fresh: _Fresh) -> None:
        """Take back what making `current` current in this run counted and emitted (not a
        withdrawal, and not a restore: the work stays restored)."""
        del self._fresh[current.id]
        kept: list[PendingEvent] = []
        for event in self.events:
            if (
                event.expression_id == current.id
                and event.kind is not ChangeKind.WITHDRAWN
                and not _restores(event)
            ):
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

    async def _existing_expression(
        self, entry: StagedDocument, existing: Expression, items: list[ProvisionItem]
    ) -> bool:
        """Update an expression in place; False when the copy is withdrawn or stale."""
        normalized = entry.document.expression
        if await self._expression_tombstoned(existing.id):
            self.changes.skipped_withdrawn += 1
            if normalized.first_seen:  # nobody sees the text, but the one before it has ended
                await self._end_before(existing.work_id, normalized, read=existing.id)
            return False
        # A correction (`lawc.runs.correct`) has the retrieval time of the copy it read again,
        # so only the run tells that another run has written the document since.
        overtaken = CORRECTS in self.run.stats and (existing.run_id or 0) > self.run.id
        if overtaken or normalized.retrieved_at < existing.retrieved_at:
            self.changes.stale += 1  # an older copy than the one published
            return False
        old = await self._linked(existing.id)
        fields = _expression_fields(normalized, entry.raw_sha256)
        if normalized.first_seen:  # our own id and dates, set when the version was first read
            fields |= {name: getattr(existing, name) for name in OURS}
        if CORRECTS in self.run.stats:  # the version can have ended since the run read it
            fields["valid_to"] = existing.valid_to
        before, same_file = existing.state, existing.raw_sha256 == entry.raw_sha256
        # The retrieval time belongs to the file, like its hash: a text that stays keeps it, so
        # a newer text is still newer than ours, whenever it comes.
        retrieved_at = normalized.retrieved_at
        if self._keep_unstated(existing, fields, entry.document.unstated):
            items = [linked.item for linked in old]
            retrieved_at = existing.retrieved_at
        ops = align([linked.item for linked in old], items)
        text_changed = any(op.op is not ChangeOp.UNCHANGED for op in ops)
        # The same texts, in another order or with other facts beside them.
        relinked = [(linked.item.path, linked.item.facts) for linked in old] != [
            (item.path, item.facts) for item in items
        ]
        metadata_changed = any(getattr(existing, name) != value for name, value in fields.items())
        if not (text_changed or relinked or metadata_changed):
            self.changes.unchanged += 1
            if retrieved_at > existing.retrieved_at:
                # The same bytes, seen again: record the later observation, nothing else.
                existing.retrieved_at = retrieved_at
                existing.run_id = self.run.id
                await self.session.flush()
            return True

        for name, value in fields.items():
            setattr(existing, name, value)
        existing.retrieved_at = retrieved_at
        existing.run_id = self.run.id
        await self.session.flush()
        if text_changed or relinked:
            await self.session.execute(
                delete(ExpressionProvision).where(ExpressionProvision.expression_id == existing.id)
            )
            new_ids = await self._link(existing, items, ops, old)
        if text_changed:
            self.changes.corrections += 1
            self._provision_events(ops, old, new_ids, existing, existing.id, lambda _: True)
        else:
            self.changes.metadata_updates += 1
        state_told = self._state_event(existing, existing.id, before, same_file=same_file)
        if text_changed or state_told:
            self.changes.changed += 1
            self.changes.mark_changed(existing.work_id)
        return True

    def _keep_unstated(
        self, existing: Expression, fields: dict[str, Any], unstated: tuple[str, ...]
    ) -> bool:
        """What the source left out is not known to have changed: `fields` gets the published
        value. Counted, since it also keeps what the source has really taken away. Returns
        whether the published text stays too."""
        names = set(unstated)
        text_stays = (
            f"expression.{TEXT}" in names and existing.source_format != fields["source_format"]
        )
        names.discard(f"expression.{TEXT}")
        ours, theirs = existing.published_on, fields["published_on"]
        if ours is not None and theirs is not None and theirs < ours:
            names -= {"expression.published_on", *_START}  # the first issue was missing before
        elif ours is None and not existing.source_declared:
            names -= _START  # ours was a second choice as well
        published = {name: getattr(existing, name) for name in KEEPABLE}
        kept = _keep(fields, published, sorted(names), "expression.")
        for start, end in (("valid_from", "valid_to"), ("efficacy_from", "efficacy_to")):
            first = fields[start] or fields["valid_from"]
            if kept and fields[end] is not None and fields[end] <= first:
                fields[end] = None  # not the end of this text; either side can be ours
                kept = [name for name in kept if name != f"expression.{end}"]
        metadata, before = fields["source_metadata"], existing.source_metadata
        kept += _keep(metadata, before, sorted(names), "expression.metadata.")
        if text_stays:
            kept.append(f"expression.{TEXT}")
            self.changes.kept_texts.append(str(existing.native_id))
            for name in _OF_THE_FILE:
                fields[name] = getattr(existing, name)
            metadata[INTEGRITY_KEY] = before.get(INTEGRITY_KEY)
            if metadata[INTEGRITY_KEY] is None:
                del metadata[INTEGRITY_KEY]
        self._count_kept(existing.work_id, kept)
        self.changes.lost.update(_lost(before, metadata, "expression.metadata."))
        if existing.valid_to is not None and (
            fields["valid_to"] is None or fields["valid_to"] > existing.valid_to
        ):
            self.changes.lost["expression.valid_to"] += 1
        return text_stays

    def _update_work(self, work: Work, document: NormalizedDocument) -> None:
        """A work's own fields follow the latest document, in place and without an event."""
        work.jurisdiction = document.work.jurisdiction
        if work.type != document.work.type:
            self.changes.lost["work.type"] += 1
            work.type = document.work.type
        if document.work.metadata:
            metadata = dict(document.work.metadata)
            kept = _keep(metadata, work.source_metadata, document.unstated, "work.metadata.")
            self._count_kept(work.id, kept)
            self.changes.lost.update(_lost(work.source_metadata, metadata, "work.metadata."))
            work.source_metadata = metadata

    def _count_kept(self, work_id: int, names: list[str]) -> None:
        self.changes.kept.update(names)
        if names:
            self.changes.kept_work_ids.add(work_id)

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
                    "kind": item.facts.kind,
                    "extent": _listed(item.facts.extent),
                    "source_changed_on": item.facts.source_changed_on,
                    "state": item.facts.state,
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
        correction: Callable[[AlignedProvision], bool],
    ) -> None:
        old_by_path = {linked.item.path: linked for linked in old}
        deleted = expression.source_metadata.get(DELETED_KEY) or {}
        about = {"scope": "provision", **_about(expression)}
        # What goes is told first: a provision that takes the path of a removed one is then not
        # lost by a client that keeps the text by path.
        for op in sorted(ops, key=lambda op: op.new is not None):
            if op.op is ChangeOp.UNCHANGED:
                continue
            corrected = correction(op)
            change_class = _class_of(op, correction=corrected)
            common = {**about, "correction": corrected, "change_class": change_class}
            previous = old_by_path[op.old.path] if op.old is not None else None
            told = op.new or op.old  # one that goes has the kind that it had
            if told is not None and told.facts.kind is not None:
                common["provision_kind"] = told.facts.kind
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
            if act := deleted.get(op.new.path):
                details["deleted_by"] = act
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

    # -- restores -- #

    async def _restore(
        self, work: Work, tombstone: Tombstone, normalized: NormalizedExpression
    ) -> _Lifted:
        """Lift the source's withdrawal of `work` when this document was retrieved after it.

        The withdrawals this document supersedes are the work's and, when the document
        matches a stored version that was withdrawn on its own, that version's. Each must
        be `source_withdrawn` and staged before the document was retrieved, or nothing is
        lifted (`REFUSED`): a takedown stays, also that of an earlier version with the same
        content, and an older copy never undoes a newer withdrawal. A withdrawal this run
        staged itself is taken back, as a superseded withdrawal: its pending
        `withdrawn` event and counts go, and clients never see the work leave (`LIFTED`).
        Otherwise the work was hidden before the run, and the caller announces it (`RESTORED`).
        """
        lifted = [tombstone]
        existing = await self._find_expression(work.id, normalized)
        if existing is not None:
            own = await self.session.scalar(
                select(Tombstone).where(Tombstone.expression_id == existing.id)
            )
            if own is not None:
                if normalized.first_seen and await self._taken_down(work.id, normalized):
                    return _Lifted.REFUSED
                lifted.append(own)
        withdrawn: list[datetime] = []
        for found in lifted:
            if found.reason != TombstoneReason.SOURCE_WITHDRAWN:
                return _Lifted.REFUSED
            withdrawn.append(await self._withdrawn_since(found, work.native_id))
            if normalized.retrieved_at <= withdrawn[-1]:
                return _Lifted.REFUSED
        for found in lifted:
            if found.run_id == self.run.id:
                self._take_back(work.id, found)
            await self.session.delete(found)
        await self.session.flush()
        log.info(
            "work %s restored: the source served it again at %s, after it was withdrawn at %s",
            work.native_id,
            normalized.retrieved_at.isoformat(),
            max(withdrawn).isoformat(),
            extra={"run_id": self.run.id, "source": self.run.source_key},
        )
        if tombstone.run_id == self.run.id:
            return _Lifted.LIFTED
        # Hidden before the run, so the hold rule counts it as a work this run creates.
        self.changes.mark_created(work.id)
        return _Lifted.RESTORED

    def _take_back(self, work_id: int, tombstone: Tombstone) -> None:
        """Undo what this run's withdrawal behind `tombstone` emitted and counted: it is
        superseded by a copy the run retrieved after staging it."""
        self._drop(
            lambda event: (
                event.kind is ChangeKind.WITHDRAWN
                and event.work_id == work_id
                and event.expression_id == tombstone.expression_id
            )
        )
        self.changes.withdrawn -= 1
        self.changes.superseded_withdrawals += 1
        if not any(event.work_id == work_id for event in self.events):
            self.changes.changed_work_ids.discard(work_id)

    def _drop(self, dropped: Callable[[PendingEvent], bool]) -> None:
        """Drop the pending events `dropped` selects, and uncount them."""
        kept: list[PendingEvent] = []
        for event in self.events:
            if dropped(event):
                self.changes.events[event.kind.value] -= 1
            else:
                kept.append(event)
        self.events = kept
        self.changes.events = +self.changes.events  # drop the kinds now at zero

    async def _withdrawn_since(self, tombstone: Tombstone, native_id: str) -> datetime:
        """When the source withdrew it: when its run staged the withdrawal (the clock of
        `retrieved_at`, as for a superseded withdrawal), or, once the retention job has
        deleted those rows, when it was published (`withdrawn_at`, never earlier)."""
        staged: datetime | None = None
        if tombstone.run_id is not None:
            staged = await self.session.scalar(
                select(func.max(StagedItem.created_at)).where(
                    StagedItem.run_id == tombstone.run_id,
                    StagedItem.kind == StagedItemKind.WITHDRAWAL,
                    StagedItem.native_id == native_id,
                )
            )
        return staged if staged is not None else tombstone.withdrawn_at

    async def _current(self, work_id: int, language: str) -> Expression | None:
        """The work's visible version in `language` in force on the run's date (the
        latest start on or before it, then the latest observation)."""
        return await self.session.scalar(
            select(Expression)
            .where(
                Expression.work_id == work_id,
                Expression.language == language,
                Expression.valid_from <= await self._run_date(),
                expression_not_tombstoned(Expression.id),
            )
            .order_by(
                Expression.valid_from.desc(), Expression.observed_at.desc(), Expression.id.desc()
            )
            .limit(1)
        )

    async def _restore_details(self, expression: Expression) -> dict[str, Any]:
        provisions = await self.session.scalar(
            select(func.count())
            .select_from(ExpressionProvision)
            .where(ExpressionProvision.expression_id == expression.id)
        )
        return {
            "scope": "work",
            **_about(expression),
            "provisions": int(provisions or 0),
            "restored": True,
        }

    async def _announce_restore(
        self, work_id: int, normalized: NormalizedExpression, start: int
    ) -> None:
        """Announce a restored work as a first sighting is: one `added` event of scope
        `work`, ahead of the document's other events (from `start`), for the version of
        the document's language that is current once the document is applied: the one in
        force on the run's date, or the document's own when none is (a version not yet in
        force). A copy stored as history therefore names the version in force. An `added`
        the document already emitted for that version (the first in its language)
        becomes this event."""
        expression = await self._current(work_id, normalized.language)
        if expression is None:
            expression = await self._find_expression(work_id, normalized)
        if expression is None:  # pragma: no cover - the document was applied just now
            msg = f"work {work_id}: the restoring document's expression is missing"
            raise ApplyError(msg)
        for event in self.events[start:]:
            if (
                event.kind is ChangeKind.ADDED
                and event.expression_id == expression.id
                and event.details["scope"] != "provision"
            ):
                event.details.update(scope="work", restored=True)
                return
        self.events.insert(
            start,
            PendingEvent(
                kind=ChangeKind.ADDED,
                work_id=work_id,
                expression_id=expression.id,
                details=await self._restore_details(expression),
            ),
        )
        self.changes.events[ChangeKind.ADDED.value] += 1

    async def _repoint_restore(self, demoted: int, current: Expression) -> None:
        """A version of this run that a restore names was replaced by a newer copy of the
        same date: the restore names `current` instead, and an `added` that `current`
        emitted of its own (the first in its language) is dropped, so a restore keeps
        exactly one `added`."""
        restore = next(
            (e for e in self.events if _restores(e) and e.expression_id == demoted), None
        )
        if restore is None:
            return
        self._drop(
            lambda event: (
                event is not restore
                and event.kind is ChangeKind.ADDED
                and event.expression_id == current.id
                and event.details["scope"] != "provision"
            )
        )
        restore.expression_id = current.id
        restore.details = await self._restore_details(current)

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
                    **self._when(entry),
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
                    **self._when(entry),
                )
            )
            self._emit(
                withdrawn_event(work.id, expression, TombstoneReason.SOURCE_WITHDRAWN, ref.note)
            )
        await self.session.flush()
        self.changes.withdrawn += 1
        self.changes.mark_changed(work.id)

    def _when(self, entry: StagedWithdrawal) -> dict[str, datetime]:
        """The tombstone's time: now, or when the copy was made for a run that reads one."""
        return {"withdrawn_at": entry.staged_at} if READ_COPIES in self.run.stats else {}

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


def _class_of(op: AlignedProvision, *, correction: bool) -> ChangeClass | None:
    """The class of a provision's change. A label never stops publishing: when the rules fail,
    the event goes out without one."""
    try:
        return classify(op.op, op.old, op.new, correction=correction)
    except Exception:
        item = op.new or op.old
        log.exception("no class for the change of %s", item.path if item else "a provision")
        return None


def _about(expression: Expression) -> dict[str, Any]:
    """What the `details` of an event say of its version: how it is when the event is written. The
    version can get another mark or page later, and an event never changes."""
    page = {} if expression.page_url is None else {"page_url": expression.page_url}
    return {
        "language": expression.language,
        "valid_from": expression.valid_from.isoformat(),
        "expression_native_id": expression.native_id,
        **_state_of(expression),
        **page,
    }


def _state_of(expression: Expression) -> dict[str, Any]:
    """The source's mark on the version and its date, only when they are set."""
    details: dict[str, Any] = {}
    if expression.state is not None:
        details["state"] = expression.state
    if expression.state_since is not None:
        details["state_since"] = expression.state_since.isoformat()
    return details


def _restores(event: PendingEvent) -> bool:
    """Whether `event` is a restored work's `added` (`Applier._announce_restore`)."""
    return event.details.get("restored") is True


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
        details |= _state_of(expression)  # and not the page: the text is gone
    return PendingEvent(
        kind=ChangeKind.WITHDRAWN,
        work_id=work_id,
        expression_id=expression.id if expression is not None else None,
        details=details,
    )

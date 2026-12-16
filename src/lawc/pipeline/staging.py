"""Staging: a run's documents and withdrawals wait in `staged_item` until its verdict.

`StagingSink` is the `DocumentSink` the pipeline hands `run_source`: each parsed
document becomes one row with the `DocRef`, the raw snapshot's SHA-256 and the parsed
`NormalizedDocument` as JSON; each withdrawal one row with its `DocRef`. A row is
committed as soon as it is written, so a run that dies keeps what it found.

`staged_item.created_at` is the sink's wall-clock time when it staged the row: the
clock the fetch layer stamps `retrieved_at` with (`datetime.now(UTC)`), so a staged
withdrawal can be compared with later retrievals (docs/pipeline.md §7). Tests may pass
their own `now`.

`stream_staged` reads a run's rows back, in staging order, as `StagedDocument` and
`StagedWithdrawal`, one row at a time, so publishing holds one document however large the
run (docs/pipeline.md §1.1); `load_staged` reads them all into a list, for small runs and
tests. docs/pipeline.md §1 explains why the parsed document is stored rather than parsed
again at publish time.
"""

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.collectors.base import DocRef, NormalizedDocument, RawSnapshot
from lawc.config import Settings
from lawc.db.models.staging import StagedItem, StagedItemKind


@dataclass(frozen=True, slots=True)
class StagedDocument:
    """A staged parsed document. `item_id` is its `staged_item.id`; `staged_at` when
    the run staged it."""

    item_id: int
    ref: DocRef
    raw_sha256: str
    document: NormalizedDocument
    staged_at: datetime


@dataclass(frozen=True, slots=True)
class StagedWithdrawal:
    """A staged withdrawal. `item_id` is its `staged_item.id`; `staged_at` when the run
    staged it (the time the source was seen to withdraw the item)."""

    item_id: int
    ref: DocRef
    staged_at: datetime


StagedEntry = StagedDocument | StagedWithdrawal


class _StagedRow(Protocol):
    """The `staged_item` columns a staged entry is read from (an ORM row or a column row)."""

    @property
    def id(self) -> int: ...
    @property
    def kind(self) -> StagedItemKind: ...
    @property
    def native_id(self) -> str: ...
    @property
    def raw_sha256(self) -> str | None: ...
    @property
    def ref(self) -> dict[str, Any]: ...
    @property
    def document(self) -> dict[str, Any] | None: ...
    @property
    def created_at(self) -> datetime: ...


class StagedItemError(ValueError):
    """A staged row that cannot be read back (it was written by hand, or by a bug)."""

    def __init__(self, item: _StagedRow, reason: str) -> None:
        self.item_id = item.id
        super().__init__(f"staged item {item.id} ({item.native_id}): {reason}")


def _utc_now() -> datetime:
    return datetime.now(UTC)


def staging_retention(settings: Settings) -> timedelta:
    """How long a finished run's staged items are kept
    (`LAWC_WORKER_STAGED_ITEM_RETENTION_DAYS`)."""
    return timedelta(days=settings.worker_staged_item_retention_days)


def staging_cutoff(retention: timedelta, now: datetime | None = None) -> datetime:
    """The `run.finished_at` before which a run is past the staging retention.

    The one cutoff for the retention job (`lawc.runs.jobs.prune_staged_items` deletes the
    items of runs that finished before it), the dead-publish sweep and `republish_run`
    (neither touches such a run), so the three cannot disagree.
    """
    return (now or _utc_now()) - retention


@dataclass
class StagingSink:
    """The pipeline's `DocumentSink`: every document and withdrawal goes to `staged_item`.

    `now` stamps each row's `created_at` (default: the wall clock, as the fetch layer).
    """

    session_factory: async_sessionmaker[AsyncSession]
    now: Callable[[], datetime] = field(default=_utc_now)

    async def document(self, run_id: int, raw: RawSnapshot, document: NormalizedDocument) -> None:
        expression = document.expression
        await self._add(
            StagedItem(
                run_id=run_id,
                kind=StagedItemKind.DOCUMENT,
                native_id=document.work.native_id,
                expression_native_id=expression.native_id,
                language=expression.language,
                raw_sha256=raw.sha256,
                ref=raw.ref.model_dump(mode="json"),
                document=document.model_dump(mode="json"),
                created_at=self.now(),
            )
        )

    async def withdrawal(self, run_id: int, ref: DocRef) -> None:
        await self._add(
            StagedItem(
                run_id=run_id,
                kind=StagedItemKind.WITHDRAWAL,
                native_id=ref.native_id,
                expression_native_id=ref.expression_native_id,
                language=ref.language,
                ref=ref.model_dump(mode="json"),
                created_at=self.now(),
            )
        )

    async def _add(self, item: StagedItem) -> None:
        async with self.session_factory.begin() as session:
            session.add(item)


def _entry(item: _StagedRow) -> StagedEntry:
    try:
        ref = DocRef.model_validate(item.ref)
        if item.kind is StagedItemKind.WITHDRAWAL:
            return StagedWithdrawal(item_id=item.id, ref=ref, staged_at=item.created_at)
        if item.raw_sha256 is None:  # pragma: no cover - the check constraint forbids it
            msg = "a staged document has no raw snapshot"
            raise ValueError(msg)
        document = NormalizedDocument.model_validate(item.document)
    except ValueError as error:  # pydantic's ValidationError is a ValueError
        raise StagedItemError(item, f"not a valid staged {item.kind.value}: {error}") from error
    return StagedDocument(
        item_id=item.id,
        ref=ref,
        raw_sha256=item.raw_sha256,
        document=document,
        staged_at=item.created_at,
    )


_COLUMNS = (
    StagedItem.id,
    StagedItem.kind,
    StagedItem.native_id,
    StagedItem.raw_sha256,
    StagedItem.ref,
    StagedItem.document,
    StagedItem.created_at,
)


async def stream_staged(session: AsyncSession, run_id: int) -> AsyncIterator[StagedEntry]:
    """A run's staged items, in the order the run staged them, one row at a time.

    Each row is read by keyset (the next `id` after the last one, on the `(run_id, id)`
    index) as plain columns, not ORM objects, and converted before the next is read: the
    caller holds one staged document at a time, however many the run staged. Rows the
    run stages meanwhile (it has finished) cannot appear.

    Raises `StagedItemError` for a row that does not hold a valid `DocRef` or document.
    """
    last = 0
    while True:
        row = (
            await session.execute(
                select(*_COLUMNS)
                .where(StagedItem.run_id == run_id, StagedItem.id > last)
                .order_by(StagedItem.id)
                .limit(1)
            )
        ).one_or_none()
        if row is None:
            return
        last = row.id
        entry = _entry(row)
        del row  # the JSON goes before the caller applies the document
        yield entry


async def load_staged(session: AsyncSession, run_id: int) -> list[StagedEntry]:
    """A run's staged items, in the order the run staged them, as one list.

    For small runs and tests: publishing streams them (`stream_staged`). Raises
    `StagedItemError` for a row that does not hold a valid `DocRef` or document.
    """
    return [entry async for entry in stream_staged(session, run_id)]

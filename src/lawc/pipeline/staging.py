"""Staging: a run's documents and withdrawals wait in `staged_item` until its verdict.

`StagingSink` is the `DocumentSink` the pipeline hands `run_source`: each parsed
document becomes one row with the `DocRef`, the raw snapshot's SHA-256 and the parsed
`NormalizedDocument` as JSON; each withdrawal one row with its `DocRef`. A row is
committed as soon as it is written, so a run that dies keeps what it found.

`staged_item.created_at` is the sink's wall-clock time when it staged the row: the
clock the fetch layer stamps `retrieved_at` with (`datetime.now(UTC)`), so a staged
withdrawal can be compared with later retrievals (docs/pipeline.md §7). Tests may pass
their own `now`.

`load_staged` reads a run's rows back, in staging order, as `StagedDocument` and
`StagedWithdrawal`. docs/pipeline.md §1 explains why the parsed document is stored
rather than parsed again at publish time.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.collectors.base import DocRef, NormalizedDocument, RawSnapshot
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


class StagedItemError(ValueError):
    """A staged row that cannot be read back (it was written by hand, or by a bug)."""

    def __init__(self, item: StagedItem, reason: str) -> None:
        self.item_id = item.id
        super().__init__(f"staged item {item.id} ({item.native_id}): {reason}")


def _utc_now() -> datetime:
    return datetime.now(UTC)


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


def _entry(item: StagedItem) -> StagedEntry:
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


async def load_staged(session: AsyncSession, run_id: int) -> list[StagedEntry]:
    """A run's staged items, in the order the run staged them.

    Raises `StagedItemError` for a row that does not hold a valid `DocRef` or document.
    """
    items = await session.scalars(
        select(StagedItem).where(StagedItem.run_id == run_id).order_by(StagedItem.id)
    )
    return [_entry(item) for item in items]

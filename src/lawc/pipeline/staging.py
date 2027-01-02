"""Staging: a run's documents and withdrawals wait in `staged_item` until its verdict.

`StagingSink` is the `DocumentSink` the pipeline hands `run_source`: each parsed
document becomes one row with the `DocRef`, the raw snapshot's SHA-256 and the parsed
`NormalizedDocument` as JSON; each withdrawal one row with its `DocRef`. A row is
committed as soon as it is written, so a run that dies keeps what it found.

`staged_item.created_at` is the sink's wall-clock time when it staged the row: the
clock the fetch layer stamps `retrieved_at` with (`datetime.now(UTC)`), so a staged
withdrawal can be compared with later retrievals (docs/pipeline.md §7). Tests may pass
their own `now`.

A document is refused (`DocumentRefusedError`, one failed document of the run) when
Postgres does not take its row, and also when the publish could not store it: an id over
`MAX_ID_BYTES`, more than `MAX_PROVISIONS` provisions, or one too large for the full-text
index. One such document would fail the publish, and with it the whole run, after days of
collecting (W54). A withdrawal Postgres does not take ends the run; only its note is mended
(`storable`).

`stream_staged` reads a run's rows back, in staging order, as `StagedDocument` and
`StagedWithdrawal`, one row at a time, so publishing holds one document however large the
run (docs/pipeline.md §1.1); `load_staged` reads them all into a list, for small runs and
tests. docs/pipeline.md §1 explains why the parsed document is stored rather than parsed
again at publish time.
"""

import logging
from collections import Counter
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from sqlalchemy import select
from sqlalchemy import text as sql_text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.blobstore import BlobStore
from lawc.collectors.base import DocRef, NormalizedDocument, RawSnapshot, ReadsStoredText
from lawc.config import Settings
from lawc.db.models.core import TEXT_SEARCH_SQL
from lawc.db.models.staging import StagedItem, StagedItemKind
from lawc.db.search import MARKED_SEARCH_SQL, search_config_for
from lawc.marked_text import is_marked
from lawc.pipeline.normalize import normalize_text
from lawc.pipeline.read_again import ReadCounts, read_version_before
from lawc.runs.service import DocumentRefusedError, refusal, storable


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


log = logging.getLogger("lawc.pipeline")

MAX_REMARKS = 50
"""How many remarks of the reader the run's stats hold; the count is whole."""
MAX_ID_BYTES = 2000
"""The longest id, type or path a document may have. Each is in an index of the published
tables, whose rows Postgres limits to 2,704 bytes."""
MAX_PROVISIONS = 5_000
"""The most provisions, and aliases, a document may have. The publish looks each kind up in
one statement of pairs, and Postgres runs out of stack at about 7,250 pairs (measured with
its default `max_stack_depth`, 2 MB). The largest published document has 2,561."""
LONG_PROVISION = 100_000
"""Characters from which a provision's full-text index is tried before it is staged. The
index holds at most 1 MB, which a shorter text cannot reach."""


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
    With `blobstore` and the source's `reader`, a new version is staged with the published
    one before it as today's reader reads it (`lawc.pipeline.read_again`).
    """

    session_factory: async_sessionmaker[AsyncSession]
    now: Callable[[], datetime] = field(default=_utc_now)
    blobstore: BlobStore | None = None
    reader: ReadsStoredText | None = None
    read_again: ReadCounts = field(default_factory=ReadCounts)
    remarks: list[str] = field(default_factory=list)  # the first `MAX_REMARKS`
    remarked: Counter[str] = field(default_factory=Counter)  # by kind

    def stats(self) -> dict[str, Any]:
        """For the run's stats: the versions read again, and what a person should look at."""
        remarks = {"kinds": dict(self.remarked), "first": list(self.remarks)}
        return {"read_again": self.read_again.stats(), "remarks": remarks}

    def _remark(self, document: NormalizedDocument) -> None:
        for remark in document.remarks:
            self.remarked[remark.partition(":")[0]] += 1
            line = f"{document.expression.native_id}: {remark}"
            log.warning("a person should look at %s", line)
            if len(self.remarks) < MAX_REMARKS:
                self.remarks.append(line[:300])

    async def document(self, run_id: int, raw: RawSnapshot, document: NormalizedDocument) -> None:
        expression = document.expression
        self._remark(document)
        if self.blobstore is not None and self.reader is not None:
            before = await read_version_before(
                self.session_factory,
                self.blobstore,
                self.reader,
                run_id,
                document,
                self.read_again,
            )
            document = document.model_copy(update={"before": before})
        _check_ids(document)
        await self._check_search_index(document)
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
        ref = ref.model_copy(update={"note": storable(ref.note)})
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
        try:
            async with self.session_factory.begin() as session:
                session.add(item)
        except (DBAPIError, UnicodeEncodeError) as error:
            if (why := refusal(error)) is None:
                raise
            msg = f"the database refuses it: {why}"
            raise DocumentRefusedError(msg) from error

    async def _check_search_index(self, document: NormalizedDocument) -> None:
        """Build the full-text index of each long provision as the publish will."""
        config = search_config_for(document.expression.language)
        marked = is_marked(document.expression.metadata)
        for provision in document.provisions:
            heading, text = provision.heading or "", provision.text
            if len(heading) + len(text) < LONG_PROVISION:
                continue
            values = {
                "config": config,
                "heading": normalize_text(heading),
                "text": normalize_text(text),
            }
            try:
                async with self.session_factory() as session:
                    await session.execute(_SEARCH_INDEX_SIZE, values)
                    if marked:
                        await session.execute(_MARKED_INDEX_SIZE, values)
            except (DBAPIError, UnicodeEncodeError) as error:
                if (why := refusal(error)) is None:
                    raise
                msg = (
                    f"provision {provision.path} ({len(text):,} characters) cannot be "
                    f"indexed for search: {why}"
                )
                raise DocumentRefusedError(msg) from error


_SEARCH_INDEX_SIZE, _MARKED_INDEX_SIZE = (
    sql_text(
        f"SELECT pg_column_size({vector}) FROM (SELECT CAST(:config AS regconfig) "  # noqa: S608
        "AS search_config, CAST(:heading AS text) AS heading, CAST(:text AS text) AS text) AS v"
    )
    for vector in (TEXT_SEARCH_SQL, MARKED_SEARCH_SQL)
)


def _check_ids(document: NormalizedDocument) -> None:
    """Refuse more ids than the publish can look up, and an id, type or path the indexes of
    the published tables cannot hold. The reason leaves the value out: one this long is text
    of the document."""
    for name, count in (
        ("provisions", len(document.provisions)),
        ("aliases", len(document.work.aliases)),
    ):
        if count > MAX_PROVISIONS:
            msg = f"it has {count:,} {name}, more than {MAX_PROVISIONS:,}"
            raise DocumentRefusedError(msg)
    ids = [
        ("the work id", document.work.native_id),
        ("the work type", document.work.type),
        ("the version id", document.expression.native_id),
        *((f"the {alias.scheme} alias", alias.value) for alias in document.work.aliases),
        *(("the path of a provision", provision.path) for provision in document.provisions),
    ]
    for name, value in ids:
        size = len((value or "").encode(errors="replace"))
        if size > MAX_ID_BYTES:
            msg = f"{name} is {size:,} bytes, more than {MAX_ID_BYTES:,}"
            raise DocumentRefusedError(msg)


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

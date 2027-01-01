"""Fetch state in Postgres: conditional-GET validators per request, and raw snapshot rows.

The `url` column holds `FetchResult.request_key`: the address of a GET, and for a POST a name
that is no address (docs/fetch-layer.md §2.1).

`DbFetchState` is the `FetchStateStore` a run gives its collector's `SourceHttp`. Before
a request it builds W4's `PriorSnapshot` from W3's `fetch_state` row; after it, it
records the outcome with `FetchStateRepository.record_fetch` and, when a body is stored,
upserts its `raw_snapshot` row. Each call is its own short transaction, so nothing is
held open while the network is slow.
"""

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.db.models import FetchOutcome as DbFetchOutcome
from lawc.db.models import RawSnapshot as RawSnapshotRow
from lawc.db.repository import FetchStateRepository
from lawc.fetch import FetchOutcome, FetchResult, PriorSnapshot


class DbFetchState:
    """Fetch state for one source, in the `fetch_state` and `raw_snapshot` tables."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession], source_id: int) -> None:
        self._sessions = session_factory
        self._source_id = source_id

    async def prior(self, url: str) -> PriorSnapshot | None:
        """The stored body's hash and validators for `url`, if a body was ever stored."""
        async with self._sessions() as session:
            state = await FetchStateRepository(session).fetch_state_for(self._source_id, url)
        if state is None or state.raw_sha256 is None:
            return None
        return PriorSnapshot(
            sha256=state.raw_sha256, etag=state.etag, last_modified=state.last_modified
        )

    async def record(self, result: FetchResult) -> None:
        """Record a fetch; for `ok` and `not_modified`, make sure its raw_snapshot row exists."""
        async with self._sessions.begin() as session:
            await self._write(session, result)

    @staticmethod
    def _status(result: FetchResult) -> int | None:
        """The tables take 100 to 599. A server's 999 is this one document's failed fetch, and
        must not end the run as an error of the database (W54)."""
        return result.status if result.status in range(100, 600) else None

    async def _write(self, session: AsyncSession, result: FetchResult) -> None:
        blob = result.blob if result.outcome.is_success else None
        if blob is not None:
            media_type = result.content_type if result.outcome is FetchOutcome.OK else None
            await session.execute(
                pg_insert(RawSnapshotRow)
                .values(
                    sha256=blob.sha256,
                    blob_key=blob.key,
                    size_bytes=blob.size,
                    media_type=media_type,
                )
                # No conflict target: two runs storing the same new bytes at once
                # can collide on either unique key (sha256 or the blob_key derived
                # from it), and both mean the row is already there.
                .on_conflict_do_nothing()
            )
        await FetchStateRepository(session).record_fetch(
            source_id=self._source_id,
            url=result.request_key,
            outcome=DbFetchOutcome(result.outcome.value),
            status=self._status(result),
            etag=result.etag,
            last_modified=result.last_modified,
            raw_sha256=blob.sha256 if blob is not None else None,
            fetched_at=result.fetched_at,
        )

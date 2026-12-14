"""DbFetchState: raw snapshot rows and fetch state, safe when two runs store the same bytes."""

import asyncio
from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from lawc.blobstore import InMemoryBlobStore
from lawc.db.models import FetchState, RawSnapshot, Source
from lawc.fetch import FetchOutcome, FetchResult, PriorSnapshot
from lawc.runs.fetch_state import DbFetchState
from lawc.runs.service import RunEnvironment


async def _source(env: RunEnvironment, key: str) -> int:
    async with env.session_factory.begin() as session:
        source_id: int | None = await session.scalar(
            pg_insert(Source).values(key=key, name=key, jurisdiction="XX").returning(Source.id)
        )
    assert source_id is not None
    return source_id


async def _ok(store: InMemoryBlobStore, url: str, body: bytes) -> FetchResult:
    blob = await store.put(body, content_type="application/json")
    return FetchResult(
        url=url,
        final_url=url,
        outcome=FetchOutcome.OK,
        status=200,
        reason="OK",
        attempts=1,
        fetched_at=datetime(2026, 12, 14, tzinfo=UTC),
        blob=blob,
        body=body,
        content_type="application/json",
        etag='"e1"',
    )


async def test_two_sources_storing_the_same_bytes_at_once(
    run_env: RunEnvironment, blobstore: InMemoryBlobStore
) -> None:
    # Two runs that fetch identical bytes (an empty feed, a shared file) record the
    # same raw_snapshot row concurrently. Neither may fail.
    # The race is only on a new hash, so every round stores new bytes.
    states = [DbFetchState(run_env.session_factory, await _source(run_env, k)) for k in "abcd"]
    rounds = 50
    for n in range(rounds):
        result = await _ok(blobstore, f"https://x.test/feed/{n}", f'{{"n": {n}}}'.encode())
        await asyncio.gather(*(state.record(result) for state in states))
    async with run_env.session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(RawSnapshot)) == rounds
        assert await session.scalar(select(func.count()).select_from(FetchState)) == 4 * rounds


async def test_prior_comes_from_the_stored_state(
    run_env: RunEnvironment, blobstore: InMemoryBlobStore
) -> None:
    state = DbFetchState(run_env.session_factory, await _source(run_env, "a"))
    assert await state.prior("https://x.test/doc") is None
    result = await _ok(blobstore, "https://x.test/doc", b"body")
    await state.record(result)
    assert await state.prior("https://x.test/doc") == PriorSnapshot(
        sha256=result.blob.sha256 if result.blob else "", etag='"e1"', last_modified=None
    )

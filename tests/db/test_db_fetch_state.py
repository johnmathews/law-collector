"""fetch_state: the validators each URL last answered with, for conditional GETs (W4, W5)."""

from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.db.models import FetchOutcome, RawSnapshot, Source
from lawc.db.repository import FetchStateRepository

URL = "https://repository.officiele-overheidspublicaties.nl/bwb/_events/2026-12-13.xml"
FIRST = datetime(2026, 12, 13, 6, 0, tzinfo=UTC)
SECOND = datetime(2026, 12, 14, 6, 0, tzinfo=UTC)


@pytest.fixture
def states(session: AsyncSession) -> FetchStateRepository:
    return FetchStateRepository(session)


async def test_an_unknown_url_has_no_state(states: FetchStateRepository, source: Source) -> None:
    assert await states.fetch_state_for(source.id, URL) is None


async def test_a_successful_fetch_records_its_validators_and_body(
    states: FetchStateRepository, source: Source, raw: RawSnapshot
) -> None:
    state = await states.record_fetch(
        source_id=source.id,
        url=URL,
        outcome=FetchOutcome.OK,
        status=200,
        etag='"abc"',
        last_modified="Sat, 13 Dec 2026 05:00:00 GMT",
        raw_sha256=raw.sha256,
        fetched_at=FIRST,
    )
    assert state == await states.fetch_state_for(source.id, URL)
    assert (state.etag, state.last_modified, state.raw_sha256) == (
        '"abc"',
        "Sat, 13 Dec 2026 05:00:00 GMT",
        raw.sha256,
    )
    assert (state.last_outcome, state.last_status, state.last_fetched_at) == (
        FetchOutcome.OK,
        200,
        FIRST,
    )


async def test_not_modified_and_failures_keep_the_stored_validators(
    states: FetchStateRepository, source: Source, raw: RawSnapshot
) -> None:
    await states.record_fetch(
        source_id=source.id,
        url=URL,
        outcome=FetchOutcome.OK,
        status=200,
        etag='"abc"',
        last_modified="Sat, 13 Dec 2026 05:00:00 GMT",
        raw_sha256=raw.sha256,
        fetched_at=FIRST,
    )
    not_modified = await states.record_fetch(
        source_id=source.id, url=URL, outcome=FetchOutcome.NOT_MODIFIED, status=304,
        fetched_at=SECOND,
    )  # fmt: skip
    assert (not_modified.etag, not_modified.raw_sha256) == ('"abc"', raw.sha256)
    assert not_modified.last_modified == "Sat, 13 Dec 2026 05:00:00 GMT"
    assert (not_modified.last_outcome, not_modified.last_status) == (
        FetchOutcome.NOT_MODIFIED,
        304,
    )
    assert not_modified.last_fetched_at == SECOND

    blocked = await states.record_fetch(
        source_id=source.id, url=URL, outcome=FetchOutcome.BLOCKED, status=202
    )
    assert (blocked.etag, blocked.raw_sha256, blocked.last_outcome) == (
        '"abc"',
        raw.sha256,
        FetchOutcome.BLOCKED,
    )
    error = await states.record_fetch(
        source_id=source.id, url=URL, outcome=FetchOutcome.ERROR, status=None
    )
    assert (error.etag, error.last_status) == ('"abc"', None)


async def test_a_304_with_a_new_etag_replaces_it(
    states: FetchStateRepository, source: Source, raw: RawSnapshot
) -> None:
    await states.record_fetch(
        source_id=source.id, url=URL, outcome=FetchOutcome.OK, status=200, etag='"abc"',
        raw_sha256=raw.sha256,
    )  # fmt: skip
    state = await states.record_fetch(
        source_id=source.id, url=URL, outcome=FetchOutcome.NOT_MODIFIED, status=304,
        etag='"abd"',
    )  # fmt: skip
    assert (state.etag, state.raw_sha256) == ('"abd"', raw.sha256)


async def test_a_new_body_replaces_every_validator(
    session: AsyncSession, states: FetchStateRepository, source: Source, raw: RawSnapshot
) -> None:
    """A 200 is the new truth: validators it does not send must not linger."""
    await states.record_fetch(
        source_id=source.id, url=URL, outcome=FetchOutcome.OK, status=200, etag='"abc"',
        last_modified="Sat, 13 Dec 2026 05:00:00 GMT", raw_sha256=raw.sha256,
    )  # fmt: skip
    digest = "b" * 64
    session.add(RawSnapshot(sha256=digest, blob_key=f"sha256/bb/bb/{digest}", size_bytes=3))
    await session.flush()
    state = await states.record_fetch(
        source_id=source.id, url=URL, outcome=FetchOutcome.OK, status=200, raw_sha256=digest
    )
    assert (state.etag, state.last_modified, state.raw_sha256) == (None, None, digest)


async def test_state_is_kept_per_source_and_url(
    session: AsyncSession, states: FetchStateRepository, source: Source
) -> None:
    other = Source(key="other", name="Other", jurisdiction="EU")
    session.add(other)
    await session.flush()
    await states.record_fetch(
        source_id=source.id, url=URL, outcome=FetchOutcome.OK, status=200, etag='"one"'
    )
    await states.record_fetch(
        source_id=other.id, url=URL, outcome=FetchOutcome.OK, status=200, etag='"two"'
    )
    await states.record_fetch(
        source_id=source.id, url=URL + "?x", outcome=FetchOutcome.GONE, status=410
    )
    first = await states.fetch_state_for(source.id, URL)
    second = await states.fetch_state_for(other.id, URL)
    assert first is not None
    assert second is not None
    assert (first.etag, second.etag) == ('"one"', '"two"')


async def test_the_body_must_be_a_stored_snapshot(
    session: AsyncSession, states: FetchStateRepository, source: Source
) -> None:
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            await states.record_fetch(
                source_id=source.id, url=URL, outcome=FetchOutcome.OK, status=200,
                raw_sha256="c" * 64,
            )  # fmt: skip


@pytest.mark.parametrize(
    ("outcome", "status"), [("fine", 200), ("ok", 99), ("ok", 600)], ids=["outcome", "low", "high"]
)
async def test_outcome_and_status_are_checked(
    session: AsyncSession, source: Source, outcome: str, status: int
) -> None:
    # Raw SQL, so the database's checks are what refuse it.
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            await session.execute(
                text(
                    "INSERT INTO fetch_state (source_id, url, last_outcome, last_status) "
                    "VALUES (:source, :url, :outcome, :status)"
                ),
                {"source": source.id, "url": URL, "outcome": outcome, "status": status},
            )

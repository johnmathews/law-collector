"""Tests for the in-memory BlobStore, the fake every unit test (and W5's) builds on.

It must behave like the S3 store: content-addressed, written once, verified on read.
"""

import pytest

from lawc.blobstore import (
    BlobIntegrityError,
    BlobNotFoundError,
    BlobStore,
    InMemoryBlobStore,
    StoredBlob,
    blob_key,
    sha256_hex,
)


def test_it_satisfies_the_blobstore_protocol() -> None:
    store: BlobStore = InMemoryBlobStore()
    assert isinstance(store, BlobStore)


async def test_put_returns_the_content_address() -> None:
    store = InMemoryBlobStore()
    blob = await store.put(b"<wet/>", content_type="application/xml")
    digest = sha256_hex(b"<wet/>")
    assert blob == StoredBlob(sha256=digest, key=blob_key(digest), size=6, created=True)
    assert store.content_type(digest) == "application/xml"


async def test_storing_the_same_bytes_twice_writes_one_object() -> None:
    store = InMemoryBlobStore()
    first = await store.put(b"same bytes")
    second = await store.put(b"same bytes", content_type="text/plain")
    assert first.created is True
    assert second.created is False
    assert second.sha256 == first.sha256
    assert store.writes == 1
    assert len(store) == 1
    # Nothing overwrites: the first writer's metadata stays.
    assert store.content_type(first.sha256) is None


async def test_get_returns_the_bytes() -> None:
    store = InMemoryBlobStore()
    blob = await store.put(b"payload")
    assert await store.get(blob.sha256) == b"payload"


async def test_get_of_a_missing_blob_raises() -> None:
    with pytest.raises(BlobNotFoundError):
        await InMemoryBlobStore().get(sha256_hex(b"never stored"))


async def test_head_reports_a_stored_blob_without_reading_it() -> None:
    store = InMemoryBlobStore()
    blob = await store.put(b"abc")
    assert await store.head(blob.sha256) == StoredBlob(
        sha256=blob.sha256, key=blob.key, size=3, created=False
    )
    assert await store.head(sha256_hex(b"other")) is None


async def test_get_verifies_the_bytes_against_their_address() -> None:
    store = InMemoryBlobStore()
    blob = await store.put(b"original")
    store.corrupt(blob.sha256, b"tampered")
    with pytest.raises(BlobIntegrityError):
        await store.get(blob.sha256)


def test_prefix_applies_to_keys() -> None:
    store = InMemoryBlobStore(prefix="t/")
    digest = sha256_hex(b"x")
    assert store.key_for(digest) == f"t/sha256/{digest[:2]}/{digest[2:4]}/{digest}"


async def test_a_file_found_damaged_is_written_over_by_its_own_bytes_only() -> None:
    store = InMemoryBlobStore()
    blob = await store.put(b"original")
    store.corrupt(blob.sha256, b"tampered")  # the same size
    assert (await store.put(b"original")).created is False  # nobody has read it yet
    with pytest.raises(BlobIntegrityError):
        await store.get(blob.sha256)
    await store.put(b"something else")
    with pytest.raises(BlobIntegrityError):
        await store.get(blob.sha256)
    assert (await store.put(b"original")).created is True
    assert await store.get(blob.sha256) == b"original"
    assert (await store.put(b"original")).created is False
    assert store.writes == 3


async def test_a_file_of_another_size_is_written_over_at_once() -> None:
    store = InMemoryBlobStore()
    blob = await store.put(b"original")
    store.corrupt(blob.sha256, b"orig")
    assert (await store.put(b"original")).created is True
    assert await store.get(blob.sha256) == b"original"

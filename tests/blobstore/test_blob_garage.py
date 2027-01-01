"""S3BlobStore against the real Garage in the local stack (skips without it, see conftest)."""

import os

import pytest

from lawc.blobstore import (
    BlobIntegrityError,
    BlobNotFoundError,
    S3BlobStore,
    blob_key,
    sha256_hex,
)


def _keys_under_prefix(store: S3BlobStore) -> list[str]:
    listed = store.client.list_objects_v2(Bucket=store.bucket, Prefix=store.prefix)
    return [item.get("Key", "") for item in listed.get("Contents", [])]


async def test_storing_the_same_bytes_twice_writes_one_object(garage_store: S3BlobStore) -> None:
    data = os.urandom(256)
    first = await garage_store.put(data, content_type="application/octet-stream")
    second = await garage_store.put(data)
    assert first.created is True
    assert second.created is False
    assert first.key == second.key == blob_key(sha256_hex(data), prefix=garage_store.prefix)
    assert _keys_under_prefix(garage_store) == [first.key]


async def test_round_trip_keeps_bytes_and_content_type(garage_store: S3BlobStore) -> None:
    data = b"<?xml version='1.0'?><toestand/>" + os.urandom(16)
    blob = await garage_store.put(data, content_type="application/xml")
    assert await garage_store.get(blob.sha256) == data
    head = await garage_store.head(blob.sha256)
    assert head is not None
    assert head.size == len(data)
    meta = garage_store.client.head_object(Bucket=garage_store.bucket, Key=blob.key)
    assert meta["ContentType"] == "application/xml"
    assert meta["Metadata"] == {"sha256": blob.sha256}


async def test_a_missing_blob_is_reported_as_missing(garage_store: S3BlobStore) -> None:
    digest = sha256_hex(os.urandom(32))
    assert await garage_store.head(digest) is None
    with pytest.raises(BlobNotFoundError):
        await garage_store.get(digest)


@pytest.mark.parametrize("same_size", [True, False])
async def test_a_damaged_object_is_written_over_by_its_own_bytes(
    garage_store: S3BlobStore, same_size: bool
) -> None:
    data = os.urandom(256)
    blob = await garage_store.put(data, content_type="application/xml")
    garage_store.client.put_object(
        Bucket=garage_store.bucket, Key=blob.key, Body=b"?" * (256 if same_size else 9)
    )
    if same_size:  # only reading it shows the damage
        assert (await garage_store.put(data)).created is False
        with pytest.raises(BlobIntegrityError):
            await garage_store.get(blob.sha256)
    assert (await garage_store.put(data, content_type="application/xml")).created is True
    assert await garage_store.get(blob.sha256) == data
    meta = garage_store.client.head_object(Bucket=garage_store.bucket, Key=blob.key)
    assert (meta["ContentType"], meta["Metadata"]) == ("application/xml", {"sha256": blob.sha256})
    assert _keys_under_prefix(garage_store) == [blob.key]
    assert (await garage_store.put(data)).created is False

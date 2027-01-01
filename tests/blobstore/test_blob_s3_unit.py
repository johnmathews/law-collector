"""Unit tests for S3BlobStore against botocore's Stubber: the exact S3 calls, no network.

The Stubber fails a test on any S3 call it was not told to expect, so "no put_object
call" is asserted by not stubbing one.
"""

import io
from collections.abc import Iterator
from typing import cast

import boto3
import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from botocore.response import StreamingBody
from botocore.stub import ANY, Stubber
from types_boto3_s3 import S3Client

from lawc.blobstore import (
    BlobIntegrityError,
    BlobNotFoundError,
    BlobStoreError,
    S3BlobStore,
    StoredBlob,
    blob_key,
    sha256_hex,
)
from lawc.config import Settings

BUCKET = "lawc-raw"
DATA = b"<toestand/>"
DIGEST = sha256_hex(DATA)
KEY = blob_key(DIGEST)


@pytest.fixture
def client() -> S3Client:
    return boto3.client(
        "s3",
        endpoint_url="http://s3.invalid:3900",
        region_name="garage",
        aws_access_key_id="GK-test",
        aws_secret_access_key="secret",
    )


@pytest.fixture
def stubber(client: S3Client) -> Iterator[Stubber]:
    with Stubber(client) as stub:
        yield stub
        stub.assert_no_pending_responses()


def _body(data: bytes) -> StreamingBody:
    return StreamingBody(io.BytesIO(data), len(data))


async def test_put_heads_first_then_writes_a_missing_object(
    client: S3Client, stubber: Stubber
) -> None:
    stubber.add_client_error(
        "head_object",
        service_error_code="404",
        http_status_code=404,
        expected_params={"Bucket": BUCKET, "Key": KEY},
    )
    stubber.add_response(
        "put_object",
        {"ETag": '"x"'},
        {
            "Bucket": BUCKET,
            "Key": KEY,
            "Body": DATA,
            "ContentType": "application/xml",
            "IfNoneMatch": "*",
            "Metadata": {"sha256": DIGEST},
        },
    )
    store = S3BlobStore(client, BUCKET)
    blob = await store.put(DATA, content_type="application/xml")
    assert blob == StoredBlob(sha256=DIGEST, key=KEY, size=len(DATA), created=True)


async def test_put_skips_the_write_when_the_key_exists(client: S3Client, stubber: Stubber) -> None:
    stubber.add_response(
        "head_object", {"ContentLength": len(DATA)}, {"Bucket": BUCKET, "Key": KEY}
    )
    # No put_object is stubbed: a write here would fail the test.
    blob = await S3BlobStore(client, BUCKET).put(DATA)
    assert blob.created is False
    assert blob.key == KEY


@pytest.mark.parametrize("found_by", ["reading it", "its size"])
async def test_a_damaged_object_is_written_over_without_the_condition(
    client: S3Client, stubber: Stubber, found_by: str
) -> None:
    """`If-None-Match: *` would keep the damaged object on a server that honours it."""
    size = len(DATA)
    store = S3BlobStore(client, BUCKET)
    if found_by == "reading it":
        stubber.add_response("get_object", {"Body": _body(b"?" * size)})
        with pytest.raises(BlobIntegrityError):
            await store.get(DIGEST)
    else:
        size -= 1
    stubber.add_response("head_object", {"ContentLength": size})
    written = {"Bucket": BUCKET, "Key": KEY, "Body": DATA, "Metadata": {"sha256": DIGEST}}
    stubber.add_response("put_object", {}, written)
    assert (await store.put(DATA)).created is True
    # Then it is as any other: one HEAD, and no write.
    stubber.add_response("head_object", {"ContentLength": len(DATA)})
    assert (await store.put(DATA)).created is False


async def test_a_concurrent_writer_winning_the_race_is_not_an_error(
    client: S3Client, stubber: Stubber
) -> None:
    stubber.add_client_error("head_object", service_error_code="404", http_status_code=404)
    stubber.add_client_error(
        "put_object", service_error_code="PreconditionFailed", http_status_code=412
    )
    blob = await S3BlobStore(client, BUCKET).put(DATA)
    assert blob.created is False


async def test_put_without_content_type_sends_none(client: S3Client, stubber: Stubber) -> None:
    stubber.add_client_error("head_object", service_error_code="404", http_status_code=404)
    stubber.add_response(
        "put_object",
        {},
        {"Bucket": BUCKET, "Key": KEY, "Body": DATA, "IfNoneMatch": "*", "Metadata": ANY},
    )
    assert (await S3BlobStore(client, BUCKET).put(DATA)).created is True


async def test_other_write_errors_propagate(client: S3Client, stubber: Stubber) -> None:
    stubber.add_client_error("head_object", service_error_code="404", http_status_code=404)
    stubber.add_client_error("put_object", service_error_code="AccessDenied", http_status_code=403)
    with pytest.raises(BlobStoreError, match="AccessDenied"):
        await S3BlobStore(client, BUCKET).put(DATA)


async def test_head_returns_none_for_a_missing_key(client: S3Client, stubber: Stubber) -> None:
    stubber.add_client_error("head_object", service_error_code="404", http_status_code=404)
    assert await S3BlobStore(client, BUCKET).head(DIGEST) is None


async def test_head_raises_on_other_errors(client: S3Client, stubber: Stubber) -> None:
    stubber.add_client_error("head_object", service_error_code="403", http_status_code=403)
    with pytest.raises(BlobStoreError):
        await S3BlobStore(client, BUCKET).head(DIGEST)


async def test_get_returns_verified_bytes(client: S3Client, stubber: Stubber) -> None:
    stubber.add_response("get_object", {"Body": _body(DATA)}, {"Bucket": BUCKET, "Key": KEY})
    assert await S3BlobStore(client, BUCKET).get(DIGEST) == DATA


async def test_get_raises_when_the_bytes_do_not_match_the_key(
    client: S3Client, stubber: Stubber
) -> None:
    stubber.add_response("get_object", {"Body": _body(b"tampered")}, {"Bucket": BUCKET, "Key": KEY})
    with pytest.raises(BlobIntegrityError):
        await S3BlobStore(client, BUCKET).get(DIGEST)


async def test_get_of_a_missing_key_raises_not_found(client: S3Client, stubber: Stubber) -> None:
    stubber.add_client_error("get_object", service_error_code="NoSuchKey", http_status_code=404)
    with pytest.raises(BlobNotFoundError):
        await S3BlobStore(client, BUCKET).get(DIGEST)


async def test_get_raises_on_other_errors(client: S3Client, stubber: Stubber) -> None:
    stubber.add_client_error("get_object", service_error_code="InternalError", http_status_code=500)
    with pytest.raises(BlobStoreError, match="InternalError"):
        await S3BlobStore(client, BUCKET).get(DIGEST)


async def test_the_prefix_is_part_of_every_key(client: S3Client, stubber: Stubber) -> None:
    prefixed = blob_key(DIGEST, prefix="w4-tests/x/")
    stubber.add_response("head_object", {"ContentLength": 1}, {"Bucket": BUCKET, "Key": prefixed})
    blob = await S3BlobStore(client, BUCKET, prefix="w4-tests/x/").head(DIGEST)
    assert blob is not None
    assert blob.key == prefixed
    assert blob.size == 1


def test_from_settings_uses_the_configured_endpoint_bucket_and_path_style() -> None:
    store = S3BlobStore.from_settings(Settings(_env_file=None))
    assert store.bucket == "lawc-raw"
    assert store.client.meta.endpoint_url == "http://localhost:3900"
    assert store.client.meta.region_name == "garage"
    # Path style: the bucket is in the path, not the host name (signing is local, no request).
    url = store.client.generate_presigned_url(
        "get_object", Params={"Bucket": "lawc-raw", "Key": "k"}
    )
    assert url.startswith("http://localhost:3900/lawc-raw/k?")


class _Unreachable:
    """Stands in for an S3 client whose endpoint refuses connections."""

    def _fail(self, **kwargs: object) -> None:
        raise EndpointConnectionError(endpoint_url="http://s3.invalid:3900")

    head_object = put_object = get_object = _fail


@pytest.mark.parametrize("operation", ["head", "put", "get"])
async def test_connection_failures_become_blobstore_errors(operation: str) -> None:
    store = S3BlobStore(cast("S3Client", _Unreachable()), BUCKET)
    with pytest.raises(BlobStoreError, match=r"s3\.invalid"):
        if operation == "head":
            await store.head(DIGEST)
        elif operation == "get":
            await store.get(DIGEST)
        else:
            store.client = cast("S3Client", _PutOnlyFails())
            await store.put(DATA)


class _PutOnlyFails(_Unreachable):
    """HEAD says "not stored", then the PUT cannot connect."""

    def head_object(self, **kwargs: object) -> None:
        raise ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, "HeadObject")

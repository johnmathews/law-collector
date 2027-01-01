"""`S3BlobStore`: raw snapshots in Garage, or any S3 API, through boto3.

boto3 is synchronous, so each call runs in a worker thread (`asyncio.to_thread`); boto3
clients are thread-safe. Writes are HEAD first and skipped when the key exists. The PUT
also carries `If-None-Match: *`: on servers that honour it (AWS S3), a writer that loses a
race gets `412` instead of overwriting, which counts as "already stored". Garage v2.6.0
ignores the header (probed 2026-12-14), so there two racing writers can both PUT, and
since the key is the content's hash the second PUT writes identical bytes. Nothing here
deletes.

An object that is known to be damaged is written over, without the condition: one that `get`
found damaged, or whose size in the HEAD is another one. That costs the other writes no call.
"""

import asyncio
from typing import TYPE_CHECKING, Any, Self

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from lawc.blobstore.base import BlobIntegrityError, BlobNotFoundError, BlobStoreError, StoredBlob
from lawc.blobstore.keys import blob_key, sha256_hex
from lawc.config import Settings

if TYPE_CHECKING:
    from types_boto3_s3 import S3Client

# A concurrent conditional write: another writer got there first (412), or is mid-write
# (409 on AWS). Either way the same bytes end up under the key.
_LOST_RACE = {"PreconditionFailed", "ConditionalRequestConflict"}
_MISSING = {"404", "NoSuchKey", "NotFound"}


def _code(error: ClientError) -> str:
    return str(error.response.get("Error", {}).get("Code", ""))


def _status(error: ClientError) -> int:
    return int(error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 0))


def _is_missing(error: ClientError) -> bool:
    return _status(error) == 404 or _code(error) in _MISSING


class S3BlobStore:
    """A `BlobStore` on an S3 bucket. `prefix` is empty except in tests."""

    def __init__(self, client: "S3Client", bucket: str, prefix: str = "") -> None:
        blob_key("0" * 64, prefix)  # validates the prefix
        self.client = client
        self.bucket = bucket
        self.prefix = prefix
        self._damaged: set[str] = set()
        """What `get` found damaged, until it is written again."""

    @classmethod
    def from_settings(cls, settings: Settings, *, prefix: str = "") -> Self:
        """A store on `settings.s3_*`: Garage locally, R2 or S3 in a cloud."""
        client = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint_url,
            region_name=settings.s3_region,
            aws_access_key_id=settings.s3_access_key_id,
            aws_secret_access_key=settings.s3_secret_access_key.get_secret_value(),
            config=Config(
                # Garage serves buckets by path; virtual-host style needs DNS per bucket.
                s3={"addressing_style": "path"},
                # Send and check checksums only where S3 requires them, which every
                # S3-compatible server accepts. Integrity comes from the SHA-256 key.
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
                retries={"mode": "standard", "max_attempts": 3},
                connect_timeout=5,
                read_timeout=60,
            ),
        )
        return cls(client, settings.s3_bucket, prefix=prefix)

    def key_for(self, sha256: str) -> str:
        return blob_key(sha256, self.prefix)

    async def put(self, data: bytes, *, content_type: str | None = None) -> StoredBlob:
        digest = sha256_hex(data)
        key = self.key_for(digest)
        had = await self.head(digest)
        damaged = had is not None and (digest in self._damaged or had.size != len(data))
        if had is not None and not damaged:
            return StoredBlob(sha256=digest, key=key, size=len(data), created=False)
        extra: dict[str, Any] = {} if damaged else {"IfNoneMatch": "*"}
        if content_type:
            extra["ContentType"] = content_type
        try:
            await asyncio.to_thread(
                self.client.put_object,
                Bucket=self.bucket,
                Key=key,
                Body=data,
                Metadata={"sha256": digest},
                **extra,
            )
        except ClientError as error:
            if _code(error) in _LOST_RACE:
                return StoredBlob(sha256=digest, key=key, size=len(data), created=False)
            msg = f"put {key} in {self.bucket} failed: {_code(error)}"
            raise BlobStoreError(msg) from error
        except BotoCoreError as error:
            msg = f"put {key} in {self.bucket} failed: {error}"
            raise BlobStoreError(msg) from error
        self._damaged.discard(digest)
        return StoredBlob(sha256=digest, key=key, size=len(data), created=True)

    async def head(self, sha256: str) -> StoredBlob | None:
        key = self.key_for(sha256)
        try:
            meta = await asyncio.to_thread(self.client.head_object, Bucket=self.bucket, Key=key)
        except ClientError as error:
            if _is_missing(error):
                return None
            msg = f"head {key} in {self.bucket} failed: {_code(error) or _status(error)}"
            raise BlobStoreError(msg) from error
        except BotoCoreError as error:
            msg = f"head {key} in {self.bucket} failed: {error}"
            raise BlobStoreError(msg) from error
        return StoredBlob(sha256=sha256, key=key, size=meta.get("ContentLength", 0), created=False)

    async def get(self, sha256: str) -> bytes:
        key = self.key_for(sha256)
        try:
            data = await asyncio.to_thread(self._read, key)
        except ClientError as error:
            if _is_missing(error):
                msg = f"no blob stored for sha256 {sha256} ({key})"
                raise BlobNotFoundError(msg) from error
            msg = f"get {key} from {self.bucket} failed: {_code(error)}"
            raise BlobStoreError(msg) from error
        except BotoCoreError as error:
            msg = f"get {key} from {self.bucket} failed: {error}"
            raise BlobStoreError(msg) from error
        if sha256_hex(data) != sha256:
            self._damaged.add(sha256)
            msg = f"bytes stored under {key} do not hash to {sha256}"
            raise BlobIntegrityError(msg)
        return data

    def _read(self, key: str) -> bytes:
        response = self.client.get_object(Bucket=self.bucket, Key=key)
        return response["Body"].read()

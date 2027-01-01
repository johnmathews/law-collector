"""Raw snapshot store: every downloaded file, kept under the SHA-256 of its bytes.

Keys are `sha256/ab/cd/<hash>` (ADR-0004). A write is skipped when the key exists, and
nothing in this package deletes an object, or overwrites one that is whole. Callers depend
on the `BlobStore` protocol; `S3BlobStore` talks to Garage (or any S3 API) and
`InMemoryBlobStore` is the fake for tests.
"""

from lawc.blobstore.base import (
    BlobIntegrityError,
    BlobNotFoundError,
    BlobStore,
    BlobStoreError,
    StoredBlob,
)
from lawc.blobstore.keys import blob_key, sha256_hex
from lawc.blobstore.memory import InMemoryBlobStore
from lawc.blobstore.s3 import S3BlobStore

__all__ = [
    "BlobIntegrityError",
    "BlobNotFoundError",
    "BlobStore",
    "BlobStoreError",
    "InMemoryBlobStore",
    "S3BlobStore",
    "StoredBlob",
    "blob_key",
    "sha256_hex",
]

"""The `BlobStore` protocol, its result type and its errors."""

from dataclasses import dataclass
from typing import Protocol, runtime_checkable


class BlobStoreError(Exception):
    """The store could not complete an operation."""


class BlobNotFoundError(BlobStoreError):
    """No blob is stored under the requested SHA-256."""


class BlobIntegrityError(BlobStoreError):
    """The stored bytes do not hash to the address they are stored under."""


@dataclass(frozen=True, slots=True)
class StoredBlob:
    """A reference to a stored blob.

    `created` is true only for the call that wrote the object; a write skipped because
    the key already existed, and every `head`, return false.
    """

    sha256: str
    key: str
    size: int
    created: bool


@runtime_checkable
class BlobStore(Protocol):
    """Content-addressed, write-once storage for raw snapshots. Only a damaged blob is written
    over, by the bytes that its key names."""

    def key_for(self, sha256: str) -> str:
        """The object key a blob with this SHA-256 is stored under."""
        ...

    async def put(self, data: bytes, *, content_type: str | None = None) -> StoredBlob:
        """Store `data` under its SHA-256, unless that key already exists.

        A blob there is written over when it is known to be damaged: it has another size than
        `data`, or `get` of this store found that its bytes do not match."""
        ...

    async def head(self, sha256: str) -> StoredBlob | None:
        """The stored blob with this SHA-256, or None, without reading its bytes."""
        ...

    async def get(self, sha256: str) -> bytes:
        """The blob's bytes, verified against its SHA-256.

        Raises `BlobNotFoundError` or `BlobIntegrityError`.
        """
        ...

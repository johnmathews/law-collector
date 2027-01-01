"""An in-memory `BlobStore` for tests. Same rules as the S3 store, no network."""

from dataclasses import dataclass

from lawc.blobstore.base import BlobIntegrityError, BlobNotFoundError, StoredBlob
from lawc.blobstore.keys import blob_key, sha256_hex


@dataclass(slots=True)
class _Entry:
    data: bytes
    content_type: str | None


class InMemoryBlobStore:
    """A dict-backed store. `writes` counts objects actually written."""

    def __init__(self, prefix: str = "") -> None:
        blob_key("0" * 64, prefix)  # validates the prefix
        self.prefix = prefix
        self.writes = 0
        self._objects: dict[str, _Entry] = {}
        self._damaged: set[str] = set()

    def __len__(self) -> int:
        return len(self._objects)

    def key_for(self, sha256: str) -> str:
        return blob_key(sha256, self.prefix)

    async def put(self, data: bytes, *, content_type: str | None = None) -> StoredBlob:
        digest = sha256_hex(data)
        key = self.key_for(digest)
        had = self._objects.get(key)
        if had is not None and digest not in self._damaged and len(had.data) == len(data):
            return StoredBlob(sha256=digest, key=key, size=len(data), created=False)
        self._objects[key] = _Entry(data=bytes(data), content_type=content_type)
        self._damaged.discard(digest)
        self.writes += 1
        return StoredBlob(sha256=digest, key=key, size=len(data), created=True)

    async def head(self, sha256: str) -> StoredBlob | None:
        key = self.key_for(sha256)
        entry = self._objects.get(key)
        if entry is None:
            return None
        return StoredBlob(sha256=sha256, key=key, size=len(entry.data), created=False)

    async def get(self, sha256: str) -> bytes:
        entry = self._objects.get(self.key_for(sha256))
        if entry is None:
            msg = f"no blob stored for sha256 {sha256}"
            raise BlobNotFoundError(msg)
        if sha256_hex(entry.data) != sha256:
            self._damaged.add(sha256)
            msg = f"stored bytes do not match sha256 {sha256}"
            raise BlobIntegrityError(msg)
        return entry.data

    def content_type(self, sha256: str) -> str | None:
        """The content type recorded by the first write (test helper)."""
        return self._objects[self.key_for(sha256)].content_type

    def corrupt(self, sha256: str, data: bytes) -> None:
        """Replace a blob's bytes in place, to test integrity checks (test helper)."""
        self._objects[self.key_for(sha256)].data = data

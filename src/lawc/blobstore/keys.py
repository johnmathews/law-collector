"""The content-addressed key scheme: `<prefix>sha256/ab/cd/<64 hex digits>`."""

import hashlib
import re

_SHA256 = re.compile(r"[0-9a-f]{64}")
_PREFIX = re.compile(r"(?:[A-Za-z0-9._-]+/)*")


def sha256_hex(data: bytes) -> str:
    """The lowercase hex SHA-256 of `data`: a blob's address."""
    return hashlib.sha256(data).hexdigest()


def blob_key(sha256: str, prefix: str = "") -> str:
    """The object key for a blob. Two levels of two hex digits keep listings small.

    `prefix` is empty in production; tests use their own (`w4-tests/<uuid>/`) so they
    never touch real snapshots. It must be relative and end in `/`.
    """
    if not _SHA256.fullmatch(sha256):
        msg = f"not a SHA-256 in lowercase hex: {sha256!r}"
        raise ValueError(msg)
    if not _PREFIX.fullmatch(prefix) or any(part in {".", ".."} for part in prefix.split("/")):
        msg = f"key prefix must be empty or relative path segments ending in '/': {prefix!r}"
        raise ValueError(msg)
    return f"{prefix}sha256/{sha256[:2]}/{sha256[2:4]}/{sha256}"

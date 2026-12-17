"""What a fetch returns: an explicit outcome, plus the evidence behind it."""

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from lawc.blobstore import StoredBlob

_HEX = re.compile(r"[0-9a-f]+")


class FetchOutcome(StrEnum):
    """How a fetch ended. Only `ok` and `not_modified` are successes.

    - `ok`: status 200, or a status the host declares in `accept_statuses`; stored.
    - `not_modified`: 304 to a conditional request; the stored blob is reused.
    - `blocked`: a WAF or bot challenge, or 403. Never retried; the host is not contacted
      again by this Fetcher. Not `gone`: the document may well exist.
    - `not_found`: 404. `gone`: 410.
    - `throttled`: 429 after the retries, or a Retry-After too long to wait for.
    - `no_content`: 204 from a host that does not declare 204 in `accept_statuses`. Not a
      success: nothing is stored, and it is not retried. The BWB repository answers it at
      its root, where a day without an event file redirects (plan §10).
    - `error`: anything else: other statuses, network errors, oversize bodies, redirects
      to a host without a policy.
    """

    OK = "ok"
    NOT_MODIFIED = "not_modified"
    BLOCKED = "blocked"
    NOT_FOUND = "not_found"
    GONE = "gone"
    THROTTLED = "throttled"
    NO_CONTENT = "no_content"
    ERROR = "error"

    @property
    def is_success(self) -> bool:
        return self in {FetchOutcome.OK, FetchOutcome.NOT_MODIFIED}


def _hex_digest(name: str, value: str | None, length: int) -> str | None:
    if value is None:
        return None
    lowered = value.strip().lower()
    if len(lowered) != length or not _HEX.fullmatch(lowered):
        msg = f"{name} must be {length} hex digits, got {value!r}"
        raise ValueError(msg)
    return lowered


@dataclass(frozen=True, slots=True)
class PriorSnapshot:
    """What the caller stored last time for this URL: the blob and its HTTP validators."""

    sha256: str
    etag: str | None = None
    last_modified: str | None = None

    def __post_init__(self) -> None:
        _hex_digest("sha256", self.sha256, 64)


@dataclass(frozen=True, slots=True)
class ExpectedDigests:
    """Hashes the source declares for a file (e.g. the BWB manifest's SHA-512).

    Hex, either case; stored lowercase.
    """

    sha256: str | None = None
    sha512: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "sha256", _hex_digest("sha256", self.sha256, 64))
        object.__setattr__(self, "sha512", _hex_digest("sha512", self.sha512, 128))


@dataclass(frozen=True, slots=True)
class FetchResult:
    """One fetch, after retries and redirects.

    `blob` is set for `ok` (the stored snapshot) and `not_modified` (the prior one).
    `body` holds the bytes for `ok`, and whatever the server sent for a failure (useful
    evidence for an incident), but only `ok` bodies are stored. `etag` and
    `last_modified` are the validators to keep for the next conditional request.
    `headers` are the final response's headers, names lower-cased (empty when no
    response came), for a collector to read a header the fields above do not carry; they
    are not part of the result's equality, hash or repr, and nothing stores them.
    """

    url: str
    final_url: str
    outcome: FetchOutcome
    status: int | None
    reason: str
    attempts: int
    fetched_at: datetime
    blob: StoredBlob | None = None
    body: bytes | None = None
    content_type: str | None = None
    etag: str | None = None
    last_modified: str | None = None
    sha512: str | None = None
    headers: Mapping[str, str] = field(default_factory=dict, compare=False, hash=False, repr=False)

    @property
    def ok(self) -> bool:
        return self.outcome.is_success

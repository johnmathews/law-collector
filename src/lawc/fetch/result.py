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
    - `blocked`: a refusal (`classify.REFUSED_BY`). Never retried; the host is not contacted
      again by this Fetcher. Not `gone`: the document may well exist.
    - `not_found`: 404. `gone`: 410.
    - `throttled`: 429 after the retries, or any retried status (a 503, say) whose
      Retry-After is too long to wait for.
    - `no_content`: 204 from a host that does not declare 204 in `accept_statuses`. Not a
      success: nothing is stored, and it is not retried. The BWB repository answers it at
      its root, where a day without an event file redirects (plan §10).
    - `error`: anything else: other statuses, network errors, oversize bodies, redirects
      to a host without a policy, any redirect of a POST, an answer that holds our key.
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

    Hex, either case; stored lowercase. `size` is the file's length in bytes, when the
    source declares it too: with it, a body whose size *and* hash both disagree is
    accepted as `unverified` (a stale declaration) instead of raising
    (docs/fetch-layer.md §4.1). Without it, any hash mismatch raises.
    """

    sha256: str | None = None
    sha512: str | None = None
    size: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "sha256", _hex_digest("sha256", self.sha256, 64))
        object.__setattr__(self, "sha512", _hex_digest("sha512", self.sha512, 128))
        if self.size is not None and self.size < 0:
            msg = f"size must be zero or more bytes, got {self.size}"
            raise ValueError(msg)

    @property
    def declares_a_hash(self) -> bool:
        return self.sha256 is not None or self.sha512 is not None


class Integrity(StrEnum):
    """What the source's declared hash says about a body (docs/fetch-layer.md §4.1).

    - `verified`: the source declared a hash, and the body matches it.
    - `unverified`: the source declared a hash and a size, and the body matches
      neither: the declaration is stale (the source changed the file and not its
      record). The body is kept; `FetchResult.mismatch` says what disagreed.
    - `none`: the source declared no hash, so there was nothing to check.

    A body whose size matches its declaration but whose hash does not is never any of
    these: the fetch raises `HashMismatchError`.
    """

    VERIFIED = "verified"
    UNVERIFIED = "unverified"
    NONE = "none"


@dataclass(frozen=True, slots=True)
class IntegrityMismatch:
    """Why a body is `unverified`: the hash and size declared, and those of the body served."""

    algorithm: str
    declared_hash: str
    served_hash: str
    declared_size: int
    served_size: int


@dataclass(frozen=True, slots=True)
class Verification:
    """The integrity of one body against its declared digests (`verify_body`).

    `sha512` is the body's SHA-512 when the source declared one (matching or not).
    """

    integrity: Integrity
    sha512: str | None = None
    mismatch: IntegrityMismatch | None = None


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
    `integrity` says whether an `ok` body matched the hash the source declared
    (`Integrity`); `mismatch` is set when it is `unverified`. Other outcomes, and
    `not_modified`, which carries no body, are `none` here: `SourceHttp` checks the
    stored bytes of a 304 itself.
    `request_key` is what the fetch state is stored under (`lawc.fetch.request_key`): `url`
    itself for a GET, and for a POST the address with a hash of the body.
    `variant` is the form of the document that the request asked for with headers of its own
    (`lawc.fetch.request.variant_of`): "" for the host's usual one. The fetch state does not
    know it, so the validators of one form are those of every other.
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
    integrity: Integrity = Integrity.NONE
    mismatch: IntegrityMismatch | None = None
    headers: Mapping[str, str] = field(default_factory=dict, compare=False, hash=False, repr=False)
    request_key: str = ""
    variant: str = ""

    def __post_init__(self) -> None:
        if not self.request_key:
            object.__setattr__(self, "request_key", self.url)

    @property
    def ok(self) -> bool:
        return self.outcome.is_success

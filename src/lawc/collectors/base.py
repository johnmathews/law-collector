"""The collector contract: what every source package implements and what it hands on.

This module is the contract between the collector lanes (W7, W8, W9), the pipeline (W6)
and the health and healing units (W10 to W12). docs/collectors.md explains it in prose.

A collector has four operations (`Collector`, implemented by subclassing `BaseCollector`):

- `discover(since, route=None)` yields a `DocRef` for every document that may have
  changed since `since`, or that the source withdrew (`DocRefKind.WITHDRAWN`).
- `fetch(ref)` downloads one document through the fetch layer and returns a
  `RawSnapshot`: the original bytes, already stored in the blob store.
- `parse(raw)` turns those bytes into a `NormalizedDocument`. It must be **pure**: no
  network, no database, no clock, no randomness. The same bytes always give the same
  document, so every repair can be replayed offline against golden fixtures.
- `routes()` lists the source's routes in order of preference, the official interface first.
  Self-healing switches between them. Only a person adds a route that reads web pages
  (ADR-0022).

A `NormalizedDocument` is one expression of one work: the work's identity and aliases,
the expression's dates and provenance (field names match the `expression` table), and
its provisions in document order. W6 ingests it; parsers never write to the database.
"""

import hashlib
import logging
import re
from abc import ABC, abstractmethod
from collections import Counter, defaultdict
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Collection,
    Mapping,
    Sequence,
)
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, ClassVar, Protocol, Self, runtime_checkable
from urllib.parse import urlsplit

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    field_validator,
    model_validator,
)

from lawc.blobstore import BlobIntegrityError, BlobStore
from lawc.fetch import (
    ExpectedDigests,
    Fetcher,
    FetchOutcome,
    FetchResult,
    PriorSnapshot,
    request_key,
)
from lawc.fetch.classify import is_web_page
from lawc.fetch.fetcher import verify_body
from lawc.fetch.request import json_body
from lawc.fetch.result import Integrity, IntegrityMismatch
from lawc.vocabulary import ProvisionKind, ProvisionState, VersionState

if TYPE_CHECKING:
    from lawc.collectors.marks import FileChecks
    from lawc.collectors.source_config import SourceConfig

log = logging.getLogger("lawc.collectors")

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_FROZEN = ConfigDict(frozen=True, extra="forbid")


# --- errors ---------------------------------------------------------------------- #


class CollectorError(Exception):
    """Base class for errors a collector raises."""


class ParseError(CollectorError):
    """`parse` could not turn the raw bytes into a document (a broken or unexpected file)."""


class WebPageError(ParseError):
    """The file is a page for people in place of a document, such as a notice of maintenance.
    No fault of the parser: a run counts it as a download that brought nothing."""


class FetchFailedError(CollectorError):
    """A fetch ended in an outcome other than `ok` or `not_modified`. `result` says why.
    `ref` is the reference of the file asked for, when that is not the discovered one."""

    def __init__(self, result: FetchResult, ref: "DocRef | None" = None) -> None:
        self.result = result
        self.ref = ref
        super().__init__(
            f"fetch {result.outcome.value} for {result.url}: {result.reason or result.status}"
        )


class NetworkDisabledError(CollectorError):
    """The collector tried to fetch while the network is off (replay, contract tests)."""


class UnknownRouteError(CollectorError, ValueError):
    """A route name that the collector's `routes()` does not list."""


class BackfillNotSupportedError(CollectorError):
    """The collector has no backfill route."""


# --- discovery ------------------------------------------------------------------- #


class DocRefKind(StrEnum):
    """What a discovered reference asks the run to do."""

    DOCUMENT = "document"  # fetch and parse it
    WITHDRAWN = "withdrawn"  # the source withdrew it: W6 tombstones it (F6); never fetched


class DocRef(BaseModel):
    """One discovered document, or one withdrawal.

    - `native_id` is the work's key at the source (a BWB id, a publication id, a CELLAR
      UUID). `expression_native_id` names one version, when the source has version ids.
    - `url` is where `fetch` downloads it; required for documents, unused for withdrawals.
    - `sha256`/`sha512`: hashes the source declares (a manifest), checked by the fetch layer.
      `size`: the file's length in bytes, when the source declares that too: a body whose
      size and hash both disagree is then kept as `unverified` (a stale declaration)
      instead of failing (docs/fetch-layer.md §4.1).
    - `accept`: an Accept header for this request only (content negotiation).
    - `route`: the route that discovered it. `note`: a human-readable remark, such as a
      withdrawal reason. `hints`: source-specific JSON the collector passes to itself.
    - `name`: what the source's list calls the document, for a person. When it fails, the daily
      email has nothing else to name it by than an id.
    - `source_modified`: the source's own last-modified time. It never decides whether a
      published text changed (F4). A rerun with `--reuse-run` does use it, to decide
      whether a stored file still stands (`lawc.runs.reuse`).
    """

    model_config = _FROZEN

    native_id: str = Field(min_length=1)
    kind: DocRefKind = DocRefKind.DOCUMENT
    url: str | None = None
    expression_native_id: str | None = None
    language: str | None = None
    route: str | None = None
    sha256: str | None = None
    sha512: str | None = None
    size: int | None = Field(default=None, ge=0)
    accept: str | None = None
    source_modified: datetime | None = None
    note: str | None = None
    name: str | None = None
    hints: dict[str, JsonValue] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _documents_have_a_url(self) -> Self:
        if self.kind is DocRefKind.DOCUMENT and not self.url:
            msg = "a document reference needs a url"
            raise ValueError(msg)
        return self

    def expected_digests(self) -> ExpectedDigests | None:
        """The declared hashes and size, for the fetch layer to verify; None if no hash was
        declared (a size alone is not checked)."""
        if self.sha256 is None and self.sha512 is None:
            return None
        return ExpectedDigests(sha256=self.sha256, sha512=self.sha512, size=self.size)

    @property
    def dedup_key(self) -> tuple[str, str, str | None, str | None, str | None]:
        """Two refs with this key are one document; a run fetches it once."""
        return (self.kind.value, self.native_id, self.expression_native_id, self.language, self.url)


@dataclass(frozen=True, slots=True)
class Route:
    """One official API route a collector can discover through.

    `hosts` are the hosts it contacts (each needs a policy in `source.toml`).
    `history_days` is how far back it reaches (None: no known limit); the CELLAR feed
    keeps about 400 days (F12). `backfill` says whether `backfill()` can use it, and
    `discover` whether `discover()` can: a backfill-only route has `discover=False`, and
    the healer never falls back to it.
    """

    name: str
    description: str
    hosts: tuple[str, ...]
    history_days: int | None = None
    backfill: bool = False
    discover: bool = True


# --- raw snapshots ----------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class RawSnapshot:
    """The original bytes of one document, as fetched, plus where and when they came from.

    `sha256` must be the hash of `body`; `blob_key` is where the blob store keeps them
    (None in fixtures). `not_modified` is true when the source answered 304 and the
    bytes are the stored ones. `integrity` says whether the bytes matched the hash the
    source declared (`mismatch` says what disagreed when `unverified`), and
    `source_last_modified` is the file's Last-Modified header, when it sent one.
    """

    ref: DocRef
    body: bytes
    sha256: str
    source_url: str
    retrieved_at: datetime
    media_type: str | None = None
    blob_key: str | None = None
    not_modified: bool = False
    integrity: Integrity = Integrity.NONE
    mismatch: IntegrityMismatch | None = None
    source_last_modified: str | None = None

    def __post_init__(self) -> None:
        if hashlib.sha256(self.body).hexdigest() != self.sha256:
            msg = "sha256 does not match the body"
            raise ValueError(msg)
        if self.retrieved_at.tzinfo is None:
            msg = "retrieved_at needs a timezone"
            raise ValueError(msg)

    @classmethod
    def from_bytes(
        cls,
        ref: DocRef,
        body: bytes,
        *,
        source_url: str,
        retrieved_at: datetime,
        media_type: str | None = None,
        blob_key: str | None = None,
        not_modified: bool = False,
        integrity: Integrity = Integrity.NONE,
        mismatch: IntegrityMismatch | None = None,
        source_last_modified: str | None = None,
    ) -> Self:
        return cls(
            ref=ref,
            body=body,
            sha256=hashlib.sha256(body).hexdigest(),
            source_url=source_url,
            retrieved_at=retrieved_at,
            media_type=media_type,
            blob_key=blob_key,
            not_modified=not_modified,
            integrity=integrity,
            mismatch=mismatch,
            source_last_modified=source_last_modified,
        )

    def integrity_record(self) -> dict[str, JsonValue] | None:
        """What `expression.source_metadata["integrity"]` records for these bytes.

        None when the source declared no hash (`none`: nothing is recorded); otherwise
        the status, and for `unverified` what was declared and what was served
        (docs/data-model.md).
        """
        if self.integrity is Integrity.NONE:
            return None
        record: dict[str, JsonValue] = {"status": self.integrity.value}
        if self.mismatch is not None:
            record |= {
                "algorithm": self.mismatch.algorithm,
                "declared_hash": self.mismatch.declared_hash,
                "served_hash": self.mismatch.served_hash,
                "declared_size": self.mismatch.declared_size,
                "served_size": self.mismatch.served_size,
                "source_last_modified": self.source_last_modified,
            }
        return record

    def text(self, encoding: str = "utf-8") -> str:
        """The body decoded as text."""
        return self.body.decode(encoding)


# --- the normalised document --------------------------------------------------------- #


def _not_given(value: object) -> bool:
    """A field that the source does not have stays out of the golden files."""
    return value is None or value is False


class Alias(BaseModel):
    """Another identifier of the work: a scheme (`celex`, `eli`, `oj`, `bwb`,
    `juriconnect`) and a value. Values are never checked against a shape (F23)."""

    model_config = _FROZEN

    scheme: str = Field(pattern=r"^[a-z][a-z0-9_.-]*$")
    value: str = Field(min_length=1)


def _codes(codes: tuple[str, ...]) -> tuple[str, ...]:
    if len(set(codes)) != len(codes) or not all(codes):
        msg = "extent is a list of different codes"
        raise ValueError(msg)
    return codes


Extent = Annotated[tuple[str, ...], Field(min_length=1), AfterValidator(_codes)]
"""Where a text applies, as codes of the source's own list, in the source's order."""


class NormalizedWork(BaseModel):
    """The work's identity: the `work` table's fields plus its aliases."""

    model_config = _FROZEN

    jurisdiction: str = Field(min_length=1)
    native_id: str = Field(min_length=1)
    type: str = Field(min_length=1)
    aliases: tuple[Alias, ...] = ()
    metadata: dict[str, JsonValue] = Field(default_factory=dict)

    @field_validator("aliases")
    @classmethod
    def _aliases_unique(cls, aliases: tuple[Alias, ...]) -> tuple[Alias, ...]:
        seen = Counter((alias.scheme, alias.value) for alias in aliases)
        twice = sorted(f"{scheme}:{value}" for (scheme, value), n in seen.items() if n > 1)
        if twice:
            msg = f"aliases listed twice: {', '.join(twice)}"
            raise ValueError(msg)
        return aliases


AGAIN = "~"
"""What publishing puts between a version's id and a number when the content of an earlier version
comes back (`first_seen`): `2026-03-02.5c1f77ab~2`. So no reader may use it in such an id."""


class NormalizedExpression(BaseModel):
    """One version of the work in one language. Field names are the `expression` table's.

    Intervals are half-open: `valid_to` and `efficacy_to` are the first day the text no
    longer holds (a source's inclusive end date plus one day), and None is open-ended.
    `source_declared` says whether the source stated the validity dates; if not, a file with two
    wordings shows that of the day of retrieval (`lawc.collectors.marks.day_of`). `raw_sha256`,
    `source_url` and `retrieved_at` are the provenance of the raw file it was parsed from:
    copy them from the `RawSnapshot`. `schema_version` is the format version the file
    itself declares (F15). `metadata` holds source fields that have no column.

    `first_seen` is for a source that publishes only its current text. `valid_from` is then the
    day of this reading, and publishing keeps the day on which it first saw the version. The
    `native_id` has to change with the content: the source's date of last change, and a short code
    of the source's own content, never of our text, or a better reader would make new versions.

    `extent` is a list of codes of `[extents]` in `source.toml`; None says that the source does
    not say where the text applies. `state` is a mark of the source on the whole version.
    """

    model_config = _FROZEN

    native_id: str | None = None
    language: str = Field(pattern=r"^[a-z]{2,3}$")
    title: str | None = None
    valid_from: date
    valid_to: date | None = None
    efficacy_from: date | None = None
    efficacy_to: date | None = None
    published_on: date | None = None
    gazette_ref: str | None = None
    source_declared: bool
    authoritative: bool
    authentic_url: str | None = None
    source_url: str = Field(min_length=1)
    retrieved_at: datetime
    raw_sha256: str = Field(pattern=_SHA256.pattern)
    source_format: str = Field(min_length=1)
    schema_version: str | None = None
    metadata: dict[str, JsonValue] = Field(default_factory=dict)
    first_seen: bool = Field(default=False, exclude_if=_not_given)
    extent: Extent | None = Field(default=None, exclude_if=_not_given)
    source_changed_on: date | None = Field(default=None, exclude_if=_not_given)
    state: VersionState | None = Field(default=None, exclude_if=_not_given)
    state_since: date | None = Field(default=None, exclude_if=_not_given)
    page_url: str | None = Field(default=None, min_length=1, exclude_if=_not_given)

    @model_validator(mode="after")
    def _a_state_has_its_date(self) -> Self:
        if self.state_since is not None and self.state is None:
            msg = "state_since needs a state"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _first_seen_is_our_date(self) -> Self:
        if self.first_seen and (
            self.source_declared
            or self.native_id is None
            or AGAIN in self.native_id
            or self.valid_to is not None
        ):
            msg = (
                f"first_seen needs a native_id without {AGAIN!r}, source_declared = false and no "
                "valid_to: the source publishes only its current text, so publishing sets the dates"
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _intervals(self) -> Self:
        if self.valid_to is not None and self.valid_to <= self.valid_from:
            msg = f"valid_to {self.valid_to} must be after valid_from {self.valid_from}"
            raise ValueError(msg)
        efficacy_start = self.efficacy_from or self.valid_from
        if self.efficacy_to is not None and self.efficacy_to <= efficacy_start:
            msg = f"efficacy_to {self.efficacy_to} must be after its start {efficacy_start}"
            raise ValueError(msg)
        if self.retrieved_at.tzinfo is None:
            msg = "retrieved_at needs a timezone"
            raise ValueError(msg)
        return self


class NormalizedProvision(BaseModel):
    """One provision: a stable `path` within the work (such as `art5/par1`), plus the
    number, heading and text W6 hashes to decide whether it changed.

    The other fields are not part of the hash: a change in only those is published without an
    event. `extent` None says that the version's extent holds."""

    model_config = _FROZEN

    path: str = Field(min_length=1)
    number: str | None = None
    heading: str | None = None
    text: str
    kind: ProvisionKind | None = Field(default=None, exclude_if=_not_given)
    extent: Extent | None = Field(default=None, exclude_if=_not_given)
    source_changed_on: date | None = Field(default=None, exclude_if=_not_given)
    state: ProvisionState | None = Field(default=None, exclude_if=_not_given)


class InForce(BaseModel):
    """A day on which an amendment starts to hold, and for what, in the source's words
    (`for specified purposes`). `part` None: the source names no part."""

    model_config = _FROZEN

    on: date
    part: str | None = Field(default=None, min_length=1)


class UnappliedAmendment(BaseModel):
    """An amendment that the source knows of and has not put in the law's text yet.

    `source_id` is the source's own id of the amendment, the same in every file that lists it: it
    tells publishing which amendments are new, changed or gone. `affecting` is the amending act as
    the source cites it, and `affecting_url` its official page: an http address is refused, so a
    reader whose source writes one turns it into https. `dates` has each day that the source
    gives, and `date_to_come` says that it has fixed no day yet, for all of it or for a part.
    `requires_applied` is whether the source will put it in the text; None: it does not say."""

    model_config = _FROZEN

    source_id: str = Field(min_length=1)
    affecting: str = Field(min_length=1)
    affecting_url: str | None = Field(default=None, pattern=r"^https://")
    affecting_provisions: str | None = Field(default=None, min_length=1)
    affected_provisions: str | None = Field(default=None, min_length=1)
    effect_type: str | None = Field(default=None, min_length=1)
    requires_applied: bool | None = None
    dates: tuple[InForce, ...] = ()
    date_to_come: bool = False


TEXT = "text"
"""In `NormalizedDocument.unstated`: the file is a second choice, for want of a better format."""
KEEPABLE = frozenset(
    {
        "title",
        "valid_from",
        "valid_to",
        "efficacy_from",
        "efficacy_to",
        "published_on",
        "gazette_ref",
        "source_declared",
        "authentic_url",
    }
)
"""The fields of an expression that `NormalizedDocument.unstated` may name, beside `TEXT`."""


class ReadAgain(BaseModel):
    """What the law changed since the published version before, when an older reader read that.

    Publishing compares a new version with the published text, and then a part of the
    differences is the reader's (`lawc.pipeline.read_again`)."""

    model_config = _FROZEN

    expression_id: int
    text: str
    """A hash of the published text that this was worked out with."""
    unchanged: tuple[str, ...]
    """The paths of the new version that the version before has already."""
    gone: tuple[str, ...]
    """The paths of the published text whose provision the law changed or took away, or may
    have."""
    removed: tuple[str, ...] = ()
    """Those of `gone` whose removal tells what the law did: it took the provision away, or
    no other event says what became of it."""
    already_shown: int = 0
    """How many provisions of the new version the law changed to what was published there."""
    unclear: int = 0
    """How many of `gone` only may have."""


class NormalizedDocument(BaseModel):
    """What `parse` returns: one expression of one work, with its provisions in order.

    `unstated` names the fields that the source's answer left out, or may have given in
    part, for a source whose answers are incomplete for a time (eu_cellar). Publishing then
    keeps the published value (`lawc.pipeline.apply`). Every other source leaves it empty:
    there a value that is gone was taken away. A name is `expression.<field>`,
    `expression.metadata.<key>` or `work.metadata.<key>`. It also names a field that holds a
    second choice, such as a start date taken from the document's date.

    Three names have a rule of their own in publishing. `expression.published_on` with a
    value is the first of a list that may be short, so the earlier date stays.
    `expression.valid_from` (with `source_declared`) follows it. `expression.text` keeps a
    published text that was read from a file of another format.

    `unapplied_effects` lists the amendments that are not in the law's text yet. None: the source
    does not say, and what is stored stays. Empty: the source says that there is none.

    `remarks` say what the reader decided and a person should look at, each a kind, a colon and
    the place: the run's stats count each kind and the log names the document. They are not
    published.

    `before` is set in staging, never by `parse` (`lawc.pipeline.read_again`).
    """

    model_config = _FROZEN

    work: NormalizedWork
    expression: NormalizedExpression
    provisions: tuple[NormalizedProvision, ...]
    unstated: tuple[str, ...] = Field(default=(), exclude_if=lambda names: not names)
    remarks: tuple[str, ...] = Field(default=(), exclude_if=lambda remarks: not remarks)
    unapplied_effects: tuple[UnappliedAmendment, ...] | None = Field(
        default=None, exclude_if=_not_given
    )
    before: ReadAgain | None = Field(default=None, exclude_if=lambda before: before is None)

    @field_validator("unstated")
    @classmethod
    def _unstated_can_be_kept(cls, names: tuple[str, ...]) -> tuple[str, ...]:
        for name in names:
            owner, _, rest = name.partition(".")
            key = rest.removeprefix("metadata.")
            in_metadata = owner in ("expression", "work") and key != rest and key != ""
            if not in_metadata and not (owner == "expression" and rest in KEEPABLE | {TEXT}):
                msg = f"unstated names {name!r}, which is no field that can be kept"
                raise ValueError(msg)
        return names

    @field_validator("unapplied_effects")
    @classmethod
    def _amendments_unique(
        cls, amendments: tuple[UnappliedAmendment, ...] | None
    ) -> tuple[UnappliedAmendment, ...] | None:
        seen = Counter(amendment.source_id for amendment in amendments or ())
        twice = sorted(source_id for source_id, n in seen.items() if n > 1)
        if twice:
            msg = f"unapplied amendments listed twice: {', '.join(twice)}"
            raise ValueError(msg)
        return amendments

    @field_validator("provisions")
    @classmethod
    def _paths_unique(
        cls, provisions: tuple[NormalizedProvision, ...]
    ) -> tuple[NormalizedProvision, ...]:
        seen = Counter(provision.path for provision in provisions)
        twice = sorted(path for path, n in seen.items() if n > 1)
        if twice:
            msg = f"provision paths must be unique; repeated: {', '.join(twice)}"
            raise ValueError(msg)
        return provisions


INTEGRITY_KEY = "integrity"
"""The key of `NormalizedExpression.metadata` the run sets from the raw snapshot's integrity."""


DELETED_KEY = "deleted"
"""The key of `NormalizedExpression.metadata` for the provisions that a later act deleted, in
a source that says so (eu_cellar): the act's number in the source by the provision's path. The
text of such a provision is a line that says so. Empty when the file has none; without the key
nobody has looked."""


def with_integrity(document: NormalizedDocument, raw: RawSnapshot) -> NormalizedDocument:
    """`document` with its raw snapshot's integrity in `expression.metadata["integrity"]`.

    The run service calls it after `parse` (which stays pure and never sees the fetch),
    so the staged document, and on publish `expression.source_metadata`, record it. A
    snapshot with integrity `none` leaves the document as it is.
    """
    record = raw.integrity_record()
    if record is None:
        return document
    expression = document.expression
    metadata = {**expression.metadata, INTEGRITY_KEY: record}
    return document.model_copy(
        update={"expression": expression.model_copy(update={"metadata": metadata})}
    )


def _field_paths() -> frozenset[str]:
    paths = {f"work.{name}" for name in NormalizedWork.model_fields}
    paths |= {f"expression.{name}" for name in NormalizedExpression.model_fields}
    paths |= {"provisions"} | {f"provisions.{name}" for name in NormalizedProvision.model_fields}
    return frozenset(paths)


REQUIRED_FIELD_PATHS: frozenset[str] = _field_paths()
"""Every path `source.toml`'s `health.required_fields` may name."""


def _is_blank(value: object) -> bool:
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (tuple, list, dict)):
        return len(value) == 0
    return False


def blank_counts(document: NormalizedDocument, path: str) -> tuple[int, int]:
    """(blank, total) values of a required-field path in one document.

    Blank means None, an empty or whitespace-only string, or an empty list. For
    `provisions.<field>` each provision counts once; for the others the document does.
    Raises KeyError for a path not in `REQUIRED_FIELD_PATHS`. W10 turns the sums over a
    run into null rates.
    """
    if path not in REQUIRED_FIELD_PATHS:
        msg = f"not a document field path: {path!r}"
        raise KeyError(msg)
    head, _, name = path.partition(".")
    if head == "provisions":
        if not name:
            return (int(_is_blank(document.provisions)), 1)
        values = [getattr(provision, name) for provision in document.provisions]
        return (sum(_is_blank(value) for value in values), len(values))
    part: BaseModel = document.work if head == "work" else document.expression
    return (int(_is_blank(getattr(part, name))), 1)


# --- HTTP for collectors ---------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class Fetched:
    """A fetch result plus its bytes: the new body for `ok`, the stored one for `not_modified`."""

    result: FetchResult
    body: bytes | None
    failed_before: bool = False
    """An earlier run asked it and got no answer, and this run does not ask it again."""

    @property
    def ok(self) -> bool:
        return self.result.ok and self.body is not None

    def require_body(self) -> bytes:
        """The bytes, or FetchFailedError when the fetch did not succeed."""
        if not self.ok or self.body is None:
            raise FetchFailedError(self.result)
        return self.body

    def snapshot(self, ref: DocRef) -> RawSnapshot:
        """The answer as `ref`'s raw snapshot, or FetchFailedError when the fetch failed."""
        body, result = self.require_body(), self.result
        return RawSnapshot.from_bytes(
            ref,
            body,
            source_url=result.final_url,
            retrieved_at=result.fetched_at,
            media_type=result.content_type,
            blob_key=result.blob.key if result.blob is not None else None,
            not_modified=result.outcome is FetchOutcome.NOT_MODIFIED,
            integrity=result.integrity,
            mismatch=result.mismatch,
            source_last_modified=result.last_modified,
        )


class FetchStateStore(Protocol):
    """Where a run keeps each request's validators (W3's `fetch_state`) and raw snapshot rows.

    A GET is kept under its URL. A POST is kept under `FetchResult.request_key`, which is no
    URL (docs/fetch-layer.md §2.1), and is never asked for with `prior`."""

    async def prior(self, url: str) -> PriorSnapshot | None:
        """The snapshot stored for `url` last time, for a conditional GET."""
        ...

    async def record(self, result: FetchResult) -> None:
        """Record what a fetch returned (and its raw snapshot row, for `ok`)."""
        ...


class NoFetchState:
    """A FetchStateStore that remembers nothing: every fetch is unconditional."""

    async def prior(self, url: str) -> PriorSnapshot | None:
        return None

    async def record(self, result: FetchResult) -> None:
        return None


Usable = Callable[[Fetched], bool]
"""Whether an answer that is stored already can be used again."""
KeptAnswers = Callable[
    [str, str, str, ExpectedDigests | None, Usable | None], Awaitable[Fetched | None]
]
"""Gives the answer to a request (its address, key and variant, and the declared hashes) that is
stored already, and is usable if the caller says what that means. Or None to have it sent."""
LastAnswers = Callable[[], Awaitable[Mapping[str, datetime]]]
"""Gives for each address, in the form in which it is sent, when its file last came."""

ToAskAgain = Callable[[], Awaitable[Mapping[str, str]]]
"""Gives what a collector put in `ask_again` in the last complete copy."""


async def _no_answers() -> Mapping[str, datetime]:
    return {}


async def _nothing() -> Mapping[str, str]:
    return {}


class SourceHttp:
    """The only HTTP a collector has: W4's Fetcher, plus fetch state and raw snapshots.

    `get` sends a conditional request when the URL has stored validators, records the
    outcome, and returns the bytes (loading them from the blob store after a 304; when the
    file there is damaged, it asks again without validators).
    `post_json` asks a question with a JSON body, never conditionally.
    `outcomes` counts every fetch by outcome, for the run's statistics, and
    `outcomes_by_host` the same per host: the one that gave the final answer, after any
    redirect. `web_pages` counts the web pages that came in place of a document or a list, and
    `refusal` is what the portal answered when it last refused a request. Built offline
    (`SourceHttp.offline()`), every request raises NetworkDisabledError.
    """

    def __init__(
        self,
        fetcher: Fetcher | None,
        blobstore: BlobStore | None,
        state: FetchStateStore | None = None,
    ) -> None:
        self._fetcher = fetcher
        self._store = blobstore
        self._state: FetchStateStore = state or NoFetchState()
        self.outcomes: Counter[str] = Counter()
        self.outcomes_by_host: defaultdict[str, Counter[str]] = defaultdict(Counter)
        self.web_pages = 0
        self.refusal: str | None = None
        self.kept: KeptAnswers | None = None
        """What an earlier run was answered. Such a request is not sent, and counts in no outcome.
        Only `lawc.runs.copies` sets it."""
        self.last_answers: LastAnswers = _no_answers
        """What the complete copies before this one have, for a source that only keeps copies: a
        collector can ask for what it never got, or what is newer. The same when the copy is read
        later. Empty for a source that publishes."""
        self.to_ask_again: ToAskAgain = _nothing
        """`BaseCollector.ask_again` of the last complete copy before this one, in the same way."""
        self.copy_began: datetime | None = None
        """When the copy began that this run makes or reads. Whatever a collector asks by the day
        goes by this: an answer's `fetched_at` is the time of the reading, which can be weeks
        later. None for a source that publishes."""

    @classmethod
    def offline(cls) -> Self:
        """An instance that refuses every request: for replays and the contract suite."""
        return cls(None, None)

    async def get(
        self,
        url: str,
        *,
        expected: ExpectedDigests | None = None,
        headers: Mapping[str, str] | None = None,
        conditional: bool = True,
        incomplete_if: Collection[str] = (),
        usable: Usable | None = None,
    ) -> Fetched:
        """GET `url` through the fetch layer. Failures are results; check `Fetched.ok`.

        `incomplete_if` names response headers that mark an answer as cut short: the
        fetch layer retries such an answer under the host's retry policy and, if every
        try is cut, returns it as an `error` (`Fetcher.fetch`). After a 304 the stored
        bytes are checked against `expected` by the fetch layer's rule (`verify_body`),
        so the result's `integrity` describes them as it would a 200's.

        `usable` judges an answer that is stored already, an earlier run's or the one behind a
        304: when it says no, the portal is asked again, and for the whole answer.

        A request whose `headers` ask for another form of the document than the host's own do
        (`FetchResult.variant`) is never conditional: the validators are kept per URL, and can
        be those of another form."""
        fetcher, store = self._online(url)
        variant = fetcher.variant(url, headers)
        if self.kept is not None:
            had = await self.kept(url, request_key(url), variant, expected, usable)
            if had is not None:
                if not had.failed_before:
                    size = None if had.body is None else len(had.body)
                    fetcher.answered_before(url, had.result.final_url, size, headers=headers)
                return had
        prior = await self._state.prior(url) if conditional and not variant else None
        result = await fetcher.fetch(
            url, prior=prior, expected=expected, headers=headers, incomplete_if=incomplete_if
        )
        await self._note(result)
        body = result.body if result.outcome is FetchOutcome.OK else None
        if result.outcome is FetchOutcome.NOT_MODIFIED and result.blob is not None:
            bad = None
            try:
                body = await store.get(result.blob.sha256)
            except BlobIntegrityError as error:
                bad = f"is damaged: {error}"
            if bad is None and usable is not None and not usable(Fetched(result, body)):
                bad = "is no good"
            if bad is not None or body is None:
                log.warning("%s is downloaded again, as its stored file %s", url, bad)
                return await self.get(
                    url,
                    expected=expected,
                    headers=headers,
                    conditional=False,
                    incomplete_if=incomplete_if,
                    usable=usable,
                )
            checked = verify_body(result.final_url, body, expected)
            result = replace(
                result,
                sha512=checked.sha512,
                integrity=checked.integrity,
                mismatch=checked.mismatch,
            )
        return Fetched(result=result, body=body)

    async def post_json(self, url: str, body: object, *, usable: Usable | None = None) -> Fetched:
        """POST `body` as JSON to `url`, for a question that changes nothing at the portal: it
        can be sent twice (`Fetcher.post_json`). Failures are results; check `Fetched.ok`.

        `Fetched.snapshot(ref)` makes the answer a document's raw snapshot. `usable` judges an
        answer that an earlier run has: when it says no, the portal is asked again."""
        fetcher, _ = self._online(url)
        if self.kept is not None:
            had = await self.kept(url, request_key(url, body), "", None, usable)
            if had is not None:
                if not had.failed_before:
                    size = None if had.body is None else len(had.body)
                    fetcher.answered_before(url, had.result.final_url, size, posted=json_body(body))
                return had
        result = await fetcher.post_json(url, body)
        await self._note(result)
        return Fetched(result, result.body if result.outcome is FetchOutcome.OK else None)

    def _online(self, url: str) -> tuple[Fetcher, BlobStore]:
        if self._fetcher is None or self._store is None:
            msg = f"the network is disabled here; refusing to fetch {url}"
            raise NetworkDisabledError(msg)
        return self._fetcher, self._store

    async def _note(self, result: FetchResult) -> None:
        """Count a request's outcome for the run, and record it in the fetch state."""
        self.outcomes[result.outcome.value] += 1
        host = urlsplit(result.final_url).hostname or ""
        self.outcomes_by_host[host][result.outcome.value] += 1
        self.web_pages += is_web_page(result.reason)
        if result.outcome is FetchOutcome.BLOCKED:
            self.refusal = result.reason
        await self._state.record(result)

    async def snapshot(self, ref: DocRef) -> RawSnapshot:
        """Fetch a document reference and return its raw snapshot (FetchFailedError if not)."""
        if ref.url is None:
            msg = f"{ref.native_id} has no url to fetch"
            raise CollectorError(msg)
        headers = {"Accept": ref.accept} if ref.accept else None
        fetched = await self.get(ref.url, expected=ref.expected_digests(), headers=headers)
        return fetched.snapshot(ref)


# --- the collector ------------------------------------------------------------------- #


@runtime_checkable
class Collector(Protocol):
    """What the run service and the replay harness call. Implement it with BaseCollector."""

    config: "SourceConfig"

    def routes(self) -> Sequence[Route]: ...

    def discover(self, since: datetime, *, route: str | None = None) -> AsyncIterator[DocRef]: ...

    def backfill(
        self, start: date, end: date, *, route: str | None = None
    ) -> AsyncIterator[DocRef]: ...

    async def fetch(self, ref: DocRef) -> RawSnapshot: ...

    def parse(self, raw: RawSnapshot) -> NormalizedDocument: ...

    def declared_schema_version(self, raw: RawSnapshot) -> str | None: ...


@runtime_checkable
class CountsWorks(Protocol):
    """Optional: a collector that can count, before a backfill, the works some of its
    routes would read (`lawc count`). Read-only: it asks the source, collects nothing.

    `documents_per_work` and `seconds_per_document` are the source's measured averages,
    for the estimate of documents and days.
    """

    documents_per_work: float
    seconds_per_document: float

    def countable_routes(self) -> Sequence[str]: ...

    async def count_works(self, routes: Sequence[str], start: date, end: date) -> int:
        """The distinct works the routes' parts hold together, for the window."""
        ...


@dataclass(frozen=True, slots=True)
class KnownVersion:
    """Which version of its law a document is, as the source describes it
    (`BaseCollector.version_of`)."""

    valid_from: date
    name: str | None = None
    """What people call the version (a CELEX number)."""


@dataclass(frozen=True, slots=True)
class ListedWork:
    """What a run would collect of one work in a route's list (`ComparesWorks`)."""

    work: str
    """The work's id in the source, as `lawc backfill --works` takes it."""
    name: str
    """What people call this version of it (a CELEX number), or empty."""
    documents: Mapping[str, str]
    """The `expression_native_id` of the document in each language."""
    left_out: str | None = None
    """Why the work gives no document, when it gives none."""
    described: bool = True
    """False when the source listed the work and then said nothing at all about it."""
    law: str = ""
    """The id of the law its documents belong to (`DocRef.native_id`), or empty."""
    version: KnownVersion | None = None
    """The version of that law it is; None when the source gives no date."""


@runtime_checkable
class ComparesWorks(CountsWorks, Protocol):
    """Optional: a collector whose lists can be compared with what is published
    (`lawc compare`, `lawc.runs.compare`). Read-only: it asks the source, collects nothing.

    `named_works_route` and `named_works_max` say how `lawc backfill --works` takes the
    works found missing.
    """

    named_works_route: str
    named_works_max: int

    def comparable_routes(self) -> Sequence[str]:
        """The routes that list what the source holds now, whatever the window."""
        ...

    def covers(self, route: str, work_type: str, metadata: Mapping[str, object]) -> bool:
        """Whether a published work is of the kind the route lists, from its type and its
        stored `sector` and `celex`. No request."""
        ...

    def work_of(self, expression_native_id: str) -> str:
        """The id in the source of the work a document belongs to. No request."""
        ...

    def listed_pages(self, route: str) -> AsyncIterator[list[str]]:
        """The ids of the works in the route's list, page by page."""
        ...

    def describe_batch(self) -> int:
        """How many works one request describes."""
        ...

    async def describe_works(self, works: Sequence[str]) -> list[ListedWork]:
        """What a run would collect of each work, for at most `describe_batch()` works."""
        ...

    async def why_gone(self, route: str, works: Sequence[str]) -> dict[str, str]:
        """Why works are not in the route's list, for at most `describe_batch()` works. A
        work without a known reason is left out."""
        ...


@runtime_checkable
class CollectsNamedWorks(Protocol):
    """Optional: a collector that can collect works named by their ids in the source, in
    place of a window (`lawc backfill --works`)."""

    def check_works(self, works: Sequence[str], route: str) -> None:
        """Refuse (ValueError) a list or a route it cannot take, asking the source nothing."""
        ...

    def named_works(self, works: Sequence[str], *, route: str) -> AsyncIterator[DocRef]:
        """Yield the documents of exactly these works. A work that gives none is a
        CollectorError naming it, raised before the first document."""
        ...


@dataclass(frozen=True, slots=True)
class LookBackBatch:
    """Some works that a look-back read again (`LooksBack`)."""

    works: int
    """How many works were read for this batch."""
    left: int
    """How many are still to be read after it."""
    refs: Sequence[DocRef]
    """Their documents. Each names its `expression_native_id`."""
    aliases: Mapping[str, tuple[str, str]] = field(default_factory=dict)
    """Per `expression_native_id`, an alias (scheme and value) that `parse` gives the work
    and that stays when the source puts the document under another work."""
    second_choice: Collection[str] = ()
    """The documents, by `expression_native_id`, for which the source lists only a file that
    does not replace a better one (`NormalizedDocument.unstated`, `expression.text`)."""


Listed = Callable[[int, str | None], None]
"""How a look-back tells how many works the source's lists named, and what to say in the run's
row of the lists that it could not read."""


@runtime_checkable
class LooksBack(Protocol):
    """Optional: a collector that can read again the works that changed some time ago, for a
    source that may describe a work incompletely at first (`schedule.look_back_days`,
    `lawc.runs.look_back`)."""

    def look_back(
        self, since: datetime, may_go_on: Callable[[], bool], listed: Listed
    ) -> AsyncIterator[LookBackBatch]:
        """The documents of the works changed since `since`, the oldest change first, without
        the works that this collector's `discover` read already. It withdraws nothing.
        `may_go_on` says whether there is time for one more list. `listed` hears
        of the lists before the first batch, also when an error ends them."""
        ...


@runtime_checkable
class DescribesFromStorage(Protocol):
    """Optional: a collector that can make the reference of a document it collected before
    again, from the answers of the source that are still stored (`lawc reparse
    --expressions`, `lawc.runs.correct`)."""

    def work_of(self, expression_native_id: str) -> str:
        """The id in the source of the work a document belongs to. No request."""
        ...

    def described_works(self, url: str) -> Sequence[str]:
        """The works that the answer stored for this URL describes; none for any other
        request, and for one that `described_documents` would not send again as it is.
        For the stored answer to a POST, `url` is its `lawc.fetch.request_key`, no URL."""
        ...

    async def described_documents(self, works: Sequence[str]) -> list[DocRef]:
        """The documents of the works of one stored answer, asked for with its URL."""
        ...

    def stored_snapshot_ref(self, ref: DocRef, body: bytes) -> DocRef:
        """The reference as a fetch of this stored file would have left it."""
        ...


@runtime_checkable
class ReadsStoredText(Protocol):
    """Optional: a collector whose reader gives the provisions of a stored file without its
    reference. Then a new version is not announced with changes that only the reader made
    (`lawc.pipeline.read_again`)."""

    def stored_provisions(self, body: bytes) -> Sequence[NormalizedProvision]:
        """The provisions as `parse` gives them. Pure, as `parse` is; ParseError for a file
        that it refuses."""
        ...


class BaseCollector(ABC):
    """Subclass this in `<source>/collector.py`.

    The framework builds one instance per run with the source's config and a
    `SourceHttp`. Implement `routes`, `discover` and `parse`; override `fetch` when a
    document needs more than one GET, and `backfill` when the source has a deep-history
    route. `parse` must stay pure: it may read only its argument and `self.config`.

    `emits_withdrawals`: whether discovery can ever yield a `DocRefKind.WITHDRAWN`. A
    source that sets it False promises none: a run that sees one fails, and a later run
    that died without recording its withdrawal count does not block a re-parse
    (`lawc.runs.reparse.refuse_later_runs`). Leave it True unless the source has no signal
    for a withdrawal at all.

    `checks`: the marks in the source's files with a decision for each, and a second reading
    (`lawc.collectors.marks.FileChecks`). A source that publishes needs it; the contract suite
    names the few that do not have it yet.
    """

    emits_withdrawals: ClassVar[bool] = True
    checks: ClassVar["FileChecks | None"] = None

    def __init__(self, config: "SourceConfig", http: SourceHttp) -> None:
        self.config = config
        self.http = http
        self.skipped: Counter[str] | None = None
        """Works that discovery saw and left out, per reason, for the run's row. None: this
        collector does not say, which is not the same as none skipped."""
        self.gaps: list[str] = []
        """What the collector knows to be missing from a daily copy, though each request had its
        answer: each makes the copy incomplete, and is a reason in `stats.copies.why`. The daily
        email puts it after "Today's copy is not complete:". For `collect_only` runs alone."""
        self.knows_until: datetime | None = None
        """The newest change that the portal's list names, from a collector that asks only for what
        changed by that list. A copy is not complete when the list stands still
        (`lawc.runs.copies.STANDS_STILL`)."""
        self.ask_again: dict[str, str] = {}
        """Documents that the portal answered, and not with what the collector wanted, such as a
        404 for one that the list names: each `native_id` with what the collector needs to ask for
        it. A complete copy keeps them in its row, and the next one gets them from
        `SourceHttp.to_ask_again`. Keep it small: many such answers are a gap."""
        self.counted: dict[str, JsonValue] | None = None
        """What the collector counted in the documents, for the run's row (`stats.counted`): an
        answer to a question of the owner that would take a reading of every file later."""

    @abstractmethod
    def routes(self) -> Sequence[Route]:
        """The official API routes, primary first."""

    @abstractmethod
    def discover(self, since: datetime, *, route: str | None = None) -> AsyncIterator[DocRef]:
        """Yield every document changed or withdrawn since `since`, through `route`."""

    def backfill(
        self, start: date, end: date, *, route: str | None = None
    ) -> AsyncIterator[DocRef]:
        """Yield every document of the source dated in `[start, end]` (inclusive)."""
        msg = f"{self.config.key} has no backfill route"
        raise BackfillNotSupportedError(msg)

    def version_of(self, ref: DocRef) -> KnownVersion | None:
        """The version a reference is, from the reference alone; None when it does not say. A
        document that cannot be collected is then named as missing (`lawc.db.missing`). A
        collector that wraps another one has to pass this on."""
        return None

    async def fetch(self, ref: DocRef) -> RawSnapshot:
        """Download one document. The default is one GET of `ref.url`."""
        return await self.http.snapshot(ref)

    @abstractmethod
    def parse(self, raw: RawSnapshot) -> NormalizedDocument:
        """Turn raw bytes into a document. Pure; raise ParseError for a file it cannot read."""

    def declared_schema_version(self, raw: RawSnapshot) -> str | None:
        """The format version the raw file declares, read cheaply and without parsing it all.

        The run records it for every file, even one `parse` then fails on, so a new
        version shows up as schema drift (F15) exactly when it breaks the parser. Pure,
        like `parse`; it must agree with `parse(raw).expression.schema_version`, and the
        replay checks that. Return None when the file declares nothing (the default).
        """
        return None

    def route(self, name: str | None) -> Route:
        """The named route, or the primary one for None."""
        routes = list(self.routes())
        if name is None:
            return routes[0]
        for candidate in routes:
            if candidate.name == name:
                return candidate
        known = ", ".join(r.name for r in routes)
        msg = f"{self.config.key} has no route {name!r} (routes: {known})"
        raise UnknownRouteError(msg)


class CollectorWithoutReader(BaseCollector):
    """Subclass this, in place of `BaseCollector`, for a source whose reader does not exist yet.

    Only a source with `collect_only = true` may have such a collector (the registry checks): its
    runs keep the answers, and the reader that comes later reads them (docs/collectors.md §6.6).
    """

    def parse(self, raw: RawSnapshot) -> NormalizedDocument:
        msg = f"{self.config.key} has no reader yet, so {raw.ref.native_id} cannot be read"
        raise CollectorError(msg)

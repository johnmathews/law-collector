"""The M1 tables: sources and runs, works and their versions, provisions, the change feed.

docs/data-model.md explains each table and the rules the constraints below enforce.
Migration `0001` creates them; a test checks that these models and the migrations agree.

There are no ORM relationships on purpose: code reads through explicit queries
(`lawc.db.repository`), so nothing lazy-loads behind an `await`.
"""

from datetime import date, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    CheckConstraint,
    Computed,
    ForeignKey,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    false,
    func,
)
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, REGCONFIG, TSVECTOR
from sqlalchemy.engine.default import DefaultExecutionContext
from sqlalchemy.orm import Mapped, mapped_column

from lawc.db.models.base import Base, text_enum
from lawc.db.search import search_config_for
from lawc.vocabulary import ProvisionKind, ProvisionState, VersionState

_SHA256_HEX = "~ '^[0-9a-f]{64}$'"
_LANGUAGE_CODE = "~ '^[a-z]{2,3}$'"
_EMPTY_JSON = sql_text("'{}'::jsonb")
_EMPTY_JSON_LIST = sql_text("'[]'::jsonb")
# Headings rank above body text in search results.
TEXT_SEARCH_SQL = (
    "setweight(to_tsvector(search_config, coalesce(heading, '')), 'A') || "
    "setweight(to_tsvector(search_config, text), 'B')"
)


class RunKind(StrEnum):
    """What started a run."""

    SCHEDULED = "scheduled"
    MANUAL = "manual"
    BACKFILL = "backfill"


class RunStatus(StrEnum):
    """Whether a run is still going and how it ended."""

    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class RunVerdict(StrEnum):
    """The health verdict on a run (W10), which decides whether it may publish (W6)."""

    PUBLISHABLE = "publishable"  # healthy: its changes are published
    QUARANTINED = "quarantined"  # failed its health checks: raw data kept, nothing published
    HELD = "held"  # too many documents changed at once: waits for review
    BLOCKED = "blocked"  # the source refused us (WAF, 403): back off and alert


class ChangeKind(StrEnum):
    """What a change event reports."""

    ADDED = "added"
    MODIFIED = "modified"
    REMOVED = "removed"
    RENUMBERED = "renumbered"
    WITHDRAWN = "withdrawn"
    STATE_CHANGED = "state_changed"  # a version got a mark of the source, or lost it


class TombstoneReason(StrEnum):
    """Why a work or expression was withdrawn from every read path."""

    SOURCE_WITHDRAWN = "source_withdrawn"  # the source removed it (F6)
    TAKEDOWN = "takedown"  # removed on request, under the source's takedown policy


class FetchOutcome(StrEnum):
    """How the last request for a URL ended, as the fetch layer (W4) classified it."""

    OK = "ok"  # a body was received
    NOT_MODIFIED = "not_modified"  # 304: the stored body is still current
    BLOCKED = "blocked"  # a WAF challenge or a 403: not the same as gone (F1, F2)
    NOT_FOUND = "not_found"
    GONE = "gone"
    THROTTLED = "throttled"  # 429 or 503 with Retry-After
    NO_CONTENT = "no_content"  # 204 the host does not declare: an empty answer (W12)
    ERROR = "error"  # anything else, including no response at all


class Source(Base):
    """One configured source, such as `nl_bwb`. Its settings live in its `source.toml`."""

    __tablename__ = "source"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    key: Mapped[str] = mapped_column(unique=True)
    name: Mapped[str]
    jurisdiction: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (CheckConstraint("key <> ''", name="key_not_empty"),)


class Run(Base):
    """One collection run of one source: its status, counts and health verdict."""

    __tablename__ = "run"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("source.id"))
    kind: Mapped[RunKind] = mapped_column(
        text_enum(RunKind, "kind"), server_default=RunKind.SCHEDULED.value
    )
    status: Mapped[RunStatus] = mapped_column(
        text_enum(RunStatus, "status"), server_default=RunStatus.RUNNING.value
    )
    verdict: Mapped[RunVerdict | None] = mapped_column(text_enum(RunVerdict, "verdict"))
    verdict_reason: Mapped[str | None]
    started_at: Mapped[datetime] = mapped_column(server_default=func.now())
    finished_at: Mapped[datetime | None]
    discovered_count: Mapped[int] = mapped_column(server_default="0")
    fetched_count: Mapped[int] = mapped_column(server_default="0")
    parsed_count: Mapped[int] = mapped_column(server_default="0")
    failed_count: Mapped[int] = mapped_column(server_default="0")
    changed_count: Mapped[int] = mapped_column(server_default="0")
    # Declared schema or format version -> number of documents that declared it (F15).
    schema_versions: Mapped[dict[str, Any]] = mapped_column(server_default=_EMPTY_JSON)
    # Health signals that have no column of their own (status-class mix, null rates).
    stats: Mapped[dict[str, Any]] = mapped_column(server_default=_EMPTY_JSON)
    error: Mapped[str | None]

    __table_args__ = (
        Index(None, "source_id", "started_at"),
        CheckConstraint("(status = 'running') = (finished_at IS NULL)", name="finished_when_done"),
        CheckConstraint(
            "discovered_count >= 0 AND fetched_count >= 0 AND parsed_count >= 0 "
            "AND failed_count >= 0 AND changed_count >= 0",
            name="counts_not_negative",
        ),
    )


class RawSnapshot(Base):
    """Original bytes from a source, stored once in Garage under their SHA-256."""

    __tablename__ = "raw_snapshot"

    sha256: Mapped[str] = mapped_column(primary_key=True)
    blob_key: Mapped[str] = mapped_column(unique=True)
    size_bytes: Mapped[int]
    media_type: Mapped[str | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        CheckConstraint(f"sha256 {_SHA256_HEX}", name="sha256_hex"),
        CheckConstraint("size_bytes >= 0", name="size_not_negative"),
    )


class FetchState(Base):
    """The validators one URL of one source last answered with, for conditional GETs.

    W5 writes it after each request and turns it into W4's `PriorSnapshot`.
    `lawc.db.repository.FetchStateRepository` reads and upserts it.
    """

    __tablename__ = "fetch_state"

    source_id: Mapped[int] = mapped_column(ForeignKey("source.id"), primary_key=True)
    url: Mapped[str] = mapped_column(primary_key=True)
    etag: Mapped[str | None]
    # The Last-Modified header exactly as the server sent it.
    last_modified: Mapped[str | None]
    # The stored body the validators describe; NULL until a body is stored.
    raw_sha256: Mapped[str | None] = mapped_column(ForeignKey("raw_snapshot.sha256"))
    last_outcome: Mapped[FetchOutcome] = mapped_column(text_enum(FetchOutcome, "last_outcome"))
    last_status: Mapped[int | None] = mapped_column(Integer)
    last_fetched_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "last_status IS NULL OR last_status BETWEEN 100 AND 599", name="http_status"
        ),
        CheckConstraint("url <> ''", name="url_not_empty"),
    )


class Work(Base):
    """A law or publication itself, independent of version and language."""

    __tablename__ = "work"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("source.id"))
    jurisdiction: Mapped[str]
    # The source's own key: a BWB id, a publication id, a CELLAR UUID. Never validated
    # against a fixed shape (F23).
    native_id: Mapped[str]
    type: Mapped[str]
    source_metadata: Mapped[dict[str, Any]] = mapped_column(server_default=_EMPTY_JSON)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        UniqueConstraint("source_id", "native_id"),
        Index(None, "jurisdiction", "type"),
        CheckConstraint("native_id <> ''", name="native_id_not_empty"),
    )


class IdentifierAlias(Base):
    """Another identifier that names a work: CELEX, ELI, OJ id, BWB id, Juriconnect."""

    __tablename__ = "identifier_alias"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    work_id: Mapped[int] = mapped_column(ForeignKey("work.id"), index=True)
    scheme: Mapped[str]
    value: Mapped[str] = mapped_column(index=True)
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        UniqueConstraint("scheme", "value"),
        CheckConstraint("scheme <> '' AND value <> ''", name="not_empty"),
    )


class Expression(Base):
    """One version of a work in one language, with its four kinds of date and provenance.

    Intervals are half-open: `valid_to` and `efficacy_to` are the first day the version no
    longer holds, and NULL means open-ended.
    """

    __tablename__ = "expression"
    __mapper_args__ = {"eager_defaults": True}  # noqa: RUF012 - read by SQLAlchemy

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    work_id: Mapped[int] = mapped_column(ForeignKey("work.id"))
    # The source's id for this version, such as a BWB toestand or a consolidated CELEX.
    native_id: Mapped[str | None]
    language: Mapped[str]
    title: Mapped[str | None]
    valid_from: Mapped[date]
    valid_to: Mapped[date | None]
    efficacy_from: Mapped[date | None]
    efficacy_to: Mapped[date | None]
    published_on: Mapped[date | None]
    gazette_ref: Mapped[str | None]
    observed_at: Mapped[datetime] = mapped_column(server_default=func.now())
    source_declared: Mapped[bool]
    authoritative: Mapped[bool]
    authentic_url: Mapped[str | None]
    source_url: Mapped[str]
    retrieved_at: Mapped[datetime]
    raw_sha256: Mapped[str] = mapped_column(ForeignKey("raw_snapshot.sha256"), index=True)
    source_format: Mapped[str]
    schema_version: Mapped[str | None]
    run_id: Mapped[int | None] = mapped_column(ForeignKey("run.id"), index=True)
    source_metadata: Mapped[dict[str, Any]] = mapped_column(server_default=_EMPTY_JSON)
    # Where it applies: codes of the source's own list. NULL: the source does not say.
    extent: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    # The source's own date of last change, beside the day we first saw the version.
    source_changed_on: Mapped[date | None]
    state: Mapped[VersionState | None] = mapped_column(text_enum(VersionState, "state"))
    state_since: Mapped[date | None]
    page_url: Mapped[str | None]  # the official page, for people
    updated_at: Mapped[datetime] = mapped_column(server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint("work_id", "language", "native_id"),
        # The target of expression_provision's composite key.
        UniqueConstraint("id", "work_id", "language"),
        Index(None, "work_id", "language", "valid_from"),
        # /v1/publications?date= (W15's migration 0006).
        Index(None, "published_on", "id"),
        # A document by its id alone, whatever law it is under (`lawc.db.missing`, 0012).
        Index(None, "native_id"),
        # /v1/works?state=, and the two of `expression_provision` for ?kind= and ?extent= (0019).
        # Partial: most versions have no mark and take no room in it.
        Index("ix_expression_state", "work_id", postgresql_where=sql_text("state IS NOT NULL")),
        CheckConstraint(f"language {_LANGUAGE_CODE}", name="language_code"),
        CheckConstraint(
            "valid_to IS NULL OR valid_to > valid_from", name="validity_ends_after_start"
        ),
        CheckConstraint(
            "efficacy_to IS NULL OR efficacy_to > COALESCE(efficacy_from, valid_from)",
            name="efficacy_ends_after_start",
        ),
        CheckConstraint("state_since IS NULL OR state IS NOT NULL", name="state_since_a_state"),
    )


class Provision(Base):
    """A unit of a work (an article, a paragraph) under a stable path, in every version."""

    __tablename__ = "provision"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    work_id: Mapped[int] = mapped_column(ForeignKey("work.id"))
    path: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        UniqueConstraint("work_id", "path"),
        # The target of expression_provision's composite key.
        UniqueConstraint("id", "work_id"),
        CheckConstraint("path <> ''", name="path_not_empty"),
    )


def _search_config_for_row(context: DefaultExecutionContext) -> str:
    """Default `search_config` from the row's own language (F21)."""
    parameters: dict[str, Any] = context.get_current_parameters()  # type: ignore[no-untyped-call]
    return search_config_for(str(parameters["language"]))


class ProvisionVersion(Base):
    """One distinct text of a provision in one language, deduplicated by content hash."""

    __tablename__ = "provision_version"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    provision_id: Mapped[int] = mapped_column(ForeignKey("provision.id"))
    language: Mapped[str]
    # SHA-256 (lowercase hex) of the normalised text that W6 computes. It must cover
    # every field stored here (number, heading, text), or two different rows would collide.
    text_sha256: Mapped[str]
    number: Mapped[str | None]
    heading: Mapped[str | None]
    text: Mapped[str]
    # The previous distinct text of this provision in this language; after a renumbering,
    # a version of the provision under its old path.
    predecessor_id: Mapped[int | None] = mapped_column(
        ForeignKey("provision_version.id"), index=True
    )
    search_config: Mapped[str] = mapped_column(REGCONFIG, default=_search_config_for_row)
    text_search: Mapped[str] = mapped_column(
        TSVECTOR, Computed(TEXT_SEARCH_SQL, persisted=True), deferred=True
    )
    run_id: Mapped[int | None] = mapped_column(ForeignKey("run.id"))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        UniqueConstraint("provision_id", "language", "text_sha256"),
        # The target of expression_provision's composite key.
        UniqueConstraint("id", "provision_id", "language"),
        Index(None, "text_search", postgresql_using="gin"),
        CheckConstraint(f"language {_LANGUAGE_CODE}", name="language_code"),
        CheckConstraint(f"text_sha256 {_SHA256_HEX}", name="text_sha256_hex"),
        CheckConstraint("predecessor_id <> id", name="not_own_predecessor"),
    )


class ExpressionProvision(Base):
    """Which version of each provision an expression contains, and in what order.

    The composite foreign keys make it impossible to put a provision of another work, or
    text in another language, into an expression.
    """

    __tablename__ = "expression_provision"

    expression_id: Mapped[int] = mapped_column(primary_key=True)
    provision_id: Mapped[int] = mapped_column(primary_key=True)
    provision_version_id: Mapped[int] = mapped_column(index=True)
    work_id: Mapped[int]
    language: Mapped[str]
    ordinal: Mapped[int] = mapped_column(Integer)
    # Here and not in `provision_version`, which equal texts share: the same words can be a rule
    # in one version and guidance in the next.
    kind: Mapped[ProvisionKind | None] = mapped_column(text_enum(ProvisionKind, "kind"))
    # NULL: the version's own extent holds.
    extent: Mapped[list[str] | None] = mapped_column(ARRAY(Text))
    source_changed_on: Mapped[date | None]
    state: Mapped[ProvisionState | None] = mapped_column(text_enum(ProvisionState, "state"))

    __table_args__ = (
        ForeignKeyConstraint(
            ["expression_id", "work_id", "language"],
            ["expression.id", "expression.work_id", "expression.language"],
            name="fk_expression_provision_expression",
        ),
        ForeignKeyConstraint(
            ["provision_id", "work_id"],
            ["provision.id", "provision.work_id"],
            name="fk_expression_provision_provision",
        ),
        ForeignKeyConstraint(
            ["provision_version_id", "provision_id", "language"],
            [
                "provision_version.id",
                "provision_version.provision_id",
                "provision_version.language",
            ],
            name="fk_expression_provision_provision_version",
        ),
        # Deferred, so a reorder inside one transaction may pass through duplicates.
        UniqueConstraint("expression_id", "ordinal", deferrable=True, initially="DEFERRED"),
        Index(
            "ix_expression_provision_kind",
            "kind",
            "expression_id",
            postgresql_where=sql_text("kind IS NOT NULL"),
        ),
        Index(
            "ix_expression_provision_extent",
            "expression_id",
            postgresql_where=sql_text("extent IS NOT NULL"),
        ),
        CheckConstraint("ordinal >= 0", name="ordinal_not_negative"),
    )


class UnappliedEffect(Base):
    """An amendment that the source knows of and has not put in the law's text yet (F9).

    Publishing keeps these rows equal to the list in the newest file of the law in that language
    (`lawc.pipeline.effects`). `source_ref` is the source's id of the amendment, `dates` has each
    day on which it starts to hold, with the part if only a part does, and `in_force_on` is the
    first of them. `date_to_come`: the source has fixed no day yet, for all of it or for a part.
    `observed_at` is when it was first seen, and `run_id` the last run that changed the row.
    """

    __tablename__ = "unapplied_effect"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    work_id: Mapped[int] = mapped_column(ForeignKey("work.id"))
    language: Mapped[str]
    source_ref: Mapped[str]
    expression_id: Mapped[int | None] = mapped_column(ForeignKey("expression.id"))
    affecting_ref: Mapped[str]
    affecting_url: Mapped[str | None]
    affecting_provisions: Mapped[str | None]
    affected_provisions: Mapped[str | None]
    effect_type: Mapped[str | None]
    in_force_on: Mapped[date | None]
    dates: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, server_default=_EMPTY_JSON_LIST)
    date_to_come: Mapped[bool] = mapped_column(server_default=false())
    requires_applied: Mapped[bool | None]
    details: Mapped[dict[str, Any]] = mapped_column(server_default=_EMPTY_JSON)
    observed_at: Mapped[datetime] = mapped_column(server_default=func.now())
    run_id: Mapped[int] = mapped_column(ForeignKey("run.id"))

    __table_args__ = (
        UniqueConstraint("work_id", "language", "source_ref"),
        # The order of the API's lists, and all that their number depends on (0021).
        Index(
            "ix_unapplied_effect_newest",
            "work_id",
            "language",
            sql_text("observed_at DESC"),
            sql_text("in_force_on DESC NULLS LAST"),
            sql_text("id DESC"),
            postgresql_include=["expression_id"],
        ),
    )


class EffectList(Base):
    """Of which file the stored list of unapplied amendments is, for a law in one language.

    There is a row for an empty list too: an older file may not bring back what a newer one no
    longer lists.
    """

    __tablename__ = "effect_list"

    work_id: Mapped[int] = mapped_column(
        ForeignKey("work.id"), primary_key=True, autoincrement=False
    )
    language: Mapped[str] = mapped_column(primary_key=True)
    raw_sha256: Mapped[str] = mapped_column(ForeignKey("raw_snapshot.sha256"))
    retrieved_at: Mapped[datetime]
    run_id: Mapped[int] = mapped_column(ForeignKey("run.id"))


class Tombstone(Base):
    """A withdrawn work or expression: every read path leaves it out (F6)."""

    __tablename__ = "tombstone"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    work_id: Mapped[int | None] = mapped_column(ForeignKey("work.id"), unique=True)
    expression_id: Mapped[int | None] = mapped_column(ForeignKey("expression.id"), unique=True)
    reason: Mapped[TombstoneReason] = mapped_column(text_enum(TombstoneReason, "reason"))
    note: Mapped[str | None]
    run_id: Mapped[int | None] = mapped_column(ForeignKey("run.id"))
    withdrawn_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        CheckConstraint("num_nonnulls(work_id, expression_id) = 1", name="one_target"),
    )


class ChangeEvent(Base):
    """One entry of the append-only change feed. `id` is the cursor clients page by.

    The database rejects UPDATE, DELETE and TRUNCATE, rejects an event whose run is not
    `publishable`, and serialises writers so that ids become visible in increasing order.
    """

    __tablename__ = "change_event"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    kind: Mapped[ChangeKind] = mapped_column(text_enum(ChangeKind, "kind"))
    work_id: Mapped[int] = mapped_column(ForeignKey("work.id"))
    expression_id: Mapped[int | None] = mapped_column(ForeignKey("expression.id"))
    previous_expression_id: Mapped[int | None] = mapped_column(ForeignKey("expression.id"))
    provision_id: Mapped[int | None] = mapped_column(ForeignKey("provision.id"))
    provision_version_id: Mapped[int | None] = mapped_column(ForeignKey("provision_version.id"))
    previous_provision_version_id: Mapped[int | None] = mapped_column(
        ForeignKey("provision_version.id")
    )
    run_id: Mapped[int | None] = mapped_column(ForeignKey("run.id"))
    details: Mapped[dict[str, Any]] = mapped_column(server_default=_EMPTY_JSON)
    recorded_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        Index(None, "work_id", "id"),
        CheckConstraint(
            "provision_version_id IS NULL "
            "OR provision_version_id IS DISTINCT FROM previous_provision_version_id",
            name="versions_differ",
        ),
        CheckConstraint(
            "kind <> 'withdrawn' OR (provision_id IS NULL AND provision_version_id IS NULL "
            "AND previous_provision_version_id IS NULL)",
            name="withdrawn_has_no_text",
        ),
    )

"""`staged_item`: what a run found, kept until the pipeline judges and publishes it.

A run writes nothing a client reads. `lawc.pipeline.StagingSink` turns each parsed
document and each withdrawal into one row here, in order (`id` order is staging order).
After the run, the pipeline applies the rows against the published state, asks for the
run's verdict, and publishes only a `publishable` run. The rows stay afterwards, until
the worker's hourly retention job (`LAWC_WORKER_STAGED_ITEM_RETENTION_DAYS`) deletes those
of finished runs: it keeps the rows of running, held and quarantined runs (a held run is
released from them) and of each source's latest publishable run.

docs/pipeline.md explains the design; migration `0003` creates the table.
"""

from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, Identity, Index, func
from sqlalchemy.orm import Mapped, mapped_column

from lawc.db.models.base import Base, text_enum


class StagedItemKind(StrEnum):
    """What a staged row holds."""

    DOCUMENT = "document"  # a parsed document, with the raw snapshot it came from
    WITHDRAWAL = "withdrawal"  # an item the source withdrew (F6)


class StagedItem(Base):
    """One document or withdrawal a run found, waiting for the run's verdict."""

    __tablename__ = "staged_item"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("run.id"))
    kind: Mapped[StagedItemKind] = mapped_column(text_enum(StagedItemKind, "kind"))
    # The work's key at the source, and the version and language when the source gave them.
    native_id: Mapped[str]
    expression_native_id: Mapped[str | None]
    language: Mapped[str | None]
    # The raw bytes a document was parsed from; NULL for a withdrawal.
    raw_sha256: Mapped[str | None] = mapped_column(ForeignKey("raw_snapshot.sha256"), index=True)
    # The `DocRef` as JSON (`DocRef.model_dump(mode="json")`).
    ref: Mapped[dict[str, Any]]
    # The `NormalizedDocument` exactly as `parse` returned it; NULL for a withdrawal.
    document: Mapped[dict[str, Any] | None]
    # When the run staged it. `StagingSink` stamps it with the wall clock the fetch layer
    # uses for `retrieved_at`, so a withdrawal compares with later retrievals.
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        Index(None, "run_id", "id"),
        CheckConstraint("native_id <> ''", name="native_id_not_empty"),
        CheckConstraint(
            "(kind = 'document') = (raw_sha256 IS NOT NULL AND document IS NOT NULL) "
            "AND (kind = 'document' OR (raw_sha256 IS NULL AND document IS NULL))",
            name="document_fields",
        ),
    )

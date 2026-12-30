"""`missing_version`: versions of a law that we know of and do not have (W75).

Without it an old text looks like the newest one. A published run writes a row for each
document it could not collect whose start date the source gives, and storing the document
removes it (`lawc.db.missing`). `lawc compare --record` writes the rows of what is
missing from a source's list, and removes those that the operator names with
`--remove-dropped`, when the source does not offer the document any more.

A row names the law by the source's id, not by a `work` row: a law of which we have no
version yet may get an older one later. docs/data-model.md; migration `0012`.
"""

from datetime import date, datetime
from enum import StrEnum

from sqlalchemy import CheckConstraint, ForeignKey, Identity, Index, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from lawc.db.models.base import Base, text_enum


class MissingReason(StrEnum):
    """Why we do not have it."""

    NOT_READABLE = "not_readable"  # the file came and was not taken: too large, or unreadable
    NOT_DELIVERED = "not_delivered"  # the source did not give the file it lists
    NOT_COLLECTED = "not_collected"  # listed by the source, and no run is known to have tried it


class MissingVersion(Base):
    """One document (a version in one language) that the source lists and we do not have."""

    __tablename__ = "missing_version"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("source.id"))
    # The source's ids of the document and of its law, as `expression` and `work` hold them.
    native_id: Mapped[str]
    work_native_id: Mapped[str]
    language: Mapped[str]
    valid_from: Mapped[date]
    name: Mapped[str | None]  # what people call the version: a CELEX number
    reason: Mapped[MissingReason] = mapped_column(text_enum(MissingReason, "reason"))
    # The run that last tried it (of a re-parse, the run it read again); NULL: none known.
    run_id: Mapped[int | None] = mapped_column(ForeignKey("run.id"))
    observed_at: Mapped[datetime] = mapped_column(server_default=func.now())

    __table_args__ = (
        UniqueConstraint("source_id", "native_id"),
        Index(None, "source_id", "work_native_id"),
        CheckConstraint("native_id <> ''", name="native_id_not_empty"),
    )

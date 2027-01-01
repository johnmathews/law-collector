"""`fetch_copy`: what a portal answered to each request of a run that only keeps daily copies (W4).

`lawc.runs.copies` writes it, and only for a source with `collect_only = true`. A reader that
comes later reads a day again from these rows (docs/collectors.md §6.6 and §6.7). One portal
gives over a million rows a year, so there is one index, and it holds a hash of the request.
docs/data-model.md; migration `0014`.
"""

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, Computed, ForeignKey, SmallInteger
from sqlalchemy.orm import Mapped, mapped_column

from lawc.db.models.base import Base, text_enum
from lawc.db.models.core import FetchOutcome


class FetchCopy(Base):
    """The answer that one run keeps of one request, also of one without a file."""

    __tablename__ = "fetch_copy"

    run_id: Mapped[int] = mapped_column(ForeignKey("run.id"), primary_key=True)
    # Postgres computes it from `request_key`: 16 bytes in the index in place of an address.
    request_hash: Mapped[uuid.UUID] = mapped_column(
        Computed("(md5(request_key))::uuid", persisted=True), primary_key=True
    )
    source_id: Mapped[int] = mapped_column(ForeignKey("source.id"))
    fetched_at: Mapped[datetime]
    # NULL: no answer came.
    status: Mapped[int | None] = mapped_column(SmallInteger)
    outcome: Mapped[FetchOutcome] = mapped_column(text_enum(FetchOutcome, "outcome"))
    # What was asked (`lawc.runs.copies.copy_key`): the address as it is sent, and a POST's body
    # or the form of the document that was asked for.
    request_key: Mapped[str]
    # The file; NULL when the answer has none. The key keeps the file's row for the copy.
    raw_sha256: Mapped[str | None] = mapped_column(ForeignKey("raw_snapshot.sha256"))
    media_type: Mapped[str | None]
    # Where a redirect ended; NULL when the address asked gave the answer itself.
    final_url: Mapped[str | None]

    __table_args__ = (
        CheckConstraint("status IS NULL OR status BETWEEN 100 AND 599", name="http_status"),
        CheckConstraint("request_key <> ''", name="request_key_not_empty"),
    )

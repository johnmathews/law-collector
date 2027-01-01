"""`text_check`: published texts that do not say the same as the source's file (W88).

A run compares each text with its file a second time and writes a row for each one that differs,
or that could not be compared (`lawc.runs.text_check`). A row counts from when its run is
published. It stays open until a later comparison of the text that is live finds no difference,
or a person says that our text is right. docs/data-model.md; migration `0013`.
"""

from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import CheckConstraint, ForeignKey, Identity, Index, UniqueConstraint, func, text
from sqlalchemy.orm import Mapped, mapped_column

from lawc.db.models.base import Base, text_enum


class CheckState(StrEnum):
    DIFFERS = "differs"
    FAILED = "failed"  # the comparison ended with an error
    NOT_CHECKED = "not_checked"  # a kind of file that nothing compares
    CONTRADICTS = "contradicts"  # the file is at odds with itself: shown, and never open


class SettledHow(StrEnum):
    SAME = "same"  # a later comparison found no difference
    RIGHT = "right"  # a person looked at the difference: our text is right
    BY_HAND = "by_hand"  # the comparison cannot be made; a person made it, and our text is right


class TextCheck(Base):
    """What one run's comparison said of one document."""

    __tablename__ = "text_check"

    id: Mapped[int] = mapped_column(Identity(always=True), primary_key=True)
    source_id: Mapped[int] = mapped_column(ForeignKey("source.id"))
    run_id: Mapped[int] = mapped_column(ForeignKey("run.id"))
    # The document as `expression` names it, and the file that its text was compared with.
    native_id: Mapped[str]
    raw_sha256: Mapped[str]
    # Our text as it was compared: what a person says of it counts for no other text. NULL when
    # it is not known, and then no word counts.
    shown_sha256: Mapped[str | None]
    state: Mapped[CheckState] = mapped_column(text_enum(CheckState, "state"))
    # Of a text that differs: each kind of difference and how often, such as {"extra": 1240}.
    kinds: Mapped[dict[str, Any]] = mapped_column(server_default=text("'{}'::jsonb"))
    # A short piece of the text to look for, or why it was not compared.
    detail: Mapped[str]
    found_at: Mapped[datetime] = mapped_column(server_default=func.now())
    checked_at: Mapped[datetime] = mapped_column(server_default=func.now())
    settled_at: Mapped[datetime | None]
    settled_how: Mapped[SettledHow | None] = mapped_column(text_enum(SettledHow, "settled_how"))
    settled_by: Mapped[str | None]
    settled_why: Mapped[str | None]

    __table_args__ = (
        UniqueConstraint("run_id", "native_id"),
        Index(None, "source_id", "native_id"),
        CheckConstraint("native_id <> ''", name="native_id_not_empty"),
        CheckConstraint("(settled_at IS NULL) = (settled_how IS NULL)", name="settled_with_how"),
        CheckConstraint(
            "settled_how NOT IN ('right', 'by_hand') "
            "OR (coalesce(settled_by, '') <> '' AND coalesce(settled_why, '') <> '')",
            name="said_with_who_and_why",
        ),
    )

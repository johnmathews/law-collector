"""The difference between the versions valid on two dates (docs/api.md §7.5)."""

from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from lawc.api.schemas.common import (
    NEWEST_UNAPPLIED_EFFECTS,
    UNAPPLIED_EFFECTS_TOTAL,
    MissingVersion,
    UnappliedEffect,
    Version,
    Work,
)
from lawc.product import PRODUCT


class DiffSide(BaseModel):
    """One side of a diff: a date and the version valid on it."""

    as_of: date = Field(description="The date.")
    version: Version = Field(description="The version valid on it.")


class DiffSummary(BaseModel):
    """How many provisions each kind of change touched."""

    added: int = Field(description="Provisions only in `to`.")
    removed: int = Field(description="Provisions only in `from`.")
    modified: int = Field(description="Provisions at the same path whose text changed.")
    renumbered: int = Field(description="Provisions that moved to another number or path.")
    unchanged: int = Field(description="Provisions the same in both.")


DiffKind = Literal["added", "removed", "modified", "renumbered"]
RedlineKind = Literal["fine", "coarse"]


class DiffChange(BaseModel):
    """One provision that differs. Members without `previous_` describe it in `to`."""

    kind: DiffKind = Field(description="What happened to the provision.")
    path: str | None = Field(description="Its path in `to`; null when removed.")
    previous_path: str | None = Field(description="Its path in `from`; null when added.")
    number: str | None = Field(description="Its number in `to`.")
    previous_number: str | None = Field(description="Its number in `from`.")
    heading: str | None = Field(description="Its heading in `to`.")
    previous_heading: str | None = Field(description="Its heading in `from`.")
    text: str | None = Field(description="Its text in `to`; null when removed.")
    previous_text: str | None = Field(description="Its text in `from`; null when added.")
    similarity: float | None = Field(
        description="For `renumbered`: 1.0 when only its number or path moved, below 1.0 "
        "when its text changed too. Null for the other kinds."
    )
    redline: RedlineKind = Field(
        description="How `redline_html` was made: `fine` marks the deleted and inserted "
        "words; `coarse` is the whole old text in one `<del>` and the whole new text in one "
        "`<ins>`. Coarse for a provision whose old or new text has more than 2,000 tokens "
        "(words or runs of punctuation), and for every change of a coarse diff."
    )
    redline_html: str = Field(
        description="An HTML fragment of the provision, number and heading on the first "
        "line, with deleted words in `<del>` and inserted words in `<ins>`. All source text "
        "is escaped and those two tags are the only markup; keep its `\\n` line breaks "
        "(`white-space: pre-wrap`)."
    )


class WorkDiff(BaseModel):
    """What changed in a work between two dates, in one language."""

    model_config = ConfigDict(validate_by_name=True, validate_by_alias=True)

    work: Work = Field(description="The work.")
    language: str = Field(description="The language compared, ISO 639-1.")
    from_: DiffSide = Field(alias="from", description="The earlier date and its version.")
    to: DiffSide = Field(description="The later date and its version.")
    summary: DiffSummary = Field(description="Counts of the provisions by kind of change.")
    redline: RedlineKind = Field(
        description="`coarse` when the provisions that differ hold more than 50,000 tokens, "
        "old and new texts together: then every change's redline is coarse, and a provision "
        "that moved and changed its text shows as removed plus added, not renumbered. "
        "`fine` otherwise, though a provision over 2,000 tokens still has a coarse redline."
    )
    changes: list[DiffChange] = Field(
        description="The provisions that differ, in `to`'s order, then the removed ones in "
        "`from`'s order."
    )
    unapplied_effects: list[UnappliedEffect] = Field(description=NEWEST_UNAPPLIED_EFFECTS)
    unapplied_effects_total: int = Field(description=UNAPPLIED_EFFECTS_TOTAL)
    missing_versions: list[MissingVersion] = Field(
        description=f"Versions in the same language that {PRODUCT} knows of and does not "
        "have, and that were valid on `from` or on `to` instead of the text compared, or came "
        "between that text and the date: the diff may then miss or misdate a change. Empty "
        "means that none is known, not that there is none."
    )

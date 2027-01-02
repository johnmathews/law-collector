"""A work as of a date, its versions, and one provision (docs/api.md §7.4)."""

from datetime import date

from pydantic import BaseModel, Field

from lawc.api.schemas.common import (
    ALL_MISSING_VERSIONS,
    MISSING_VERSIONS,
    UNAPPLIED_EFFECTS,
    MissingVersion,
    UnappliedEffect,
    Version,
    Work,
)


class Provision(BaseModel):
    """One provision of a version: an article, a paragraph, a preamble."""

    path: str = Field(
        description="Where it sits in the work, the same in every version: `/Artikel1`, "
        "`/Hoofdstuk1/Artikel1`."
    )
    number: str | None = Field(description="Its number as the text shows it, if it has one.")
    heading: str | None = Field(description="Its heading, if it has one.")
    text: str = Field(description="Its text, normalised; paragraphs are separated by `\\n`.")
    sha256: str = Field(
        description="SHA-256 of its normalised number, heading and text: equal hashes mean "
        "equal provisions."
    )
    deleted_by: str | None = Field(
        description="The act that deleted it, by its number in the source (`32025D1096`), when "
        "the source says so. `text` then says that it is deleted, and by which act."
    )
    redline_html: str | None = Field(
        description="For a version with `marked_changes`: an HTML fragment of the provision, "
        "number and heading on the first line, with removed words in `<del>` and new words in "
        "`<ins>` in place of the signs. All source text is escaped and those two tags are the "
        "only markup; keep its `\\n` line breaks (`white-space: pre-wrap`). Null otherwise."
    )


class WorkDocument(BaseModel):
    """A work's text as of a date, in one language."""

    work: Work = Field(description="The work.")
    as_of: date = Field(description="The date the text is valid on.")
    language: str = Field(description="The language of the text, ISO 639-1.")
    version: Version = Field(description="The version valid on `as_of`.")
    provisions: list[Provision] = Field(description="Its provisions, in document order.")
    unapplied_effects: list[UnappliedEffect] = Field(description=UNAPPLIED_EFFECTS)
    missing_versions: list[MissingVersion] = Field(description=MISSING_VERSIONS)


class VersionList(BaseModel):
    """Every version of a work still served."""

    work: Work = Field(description="The work.")
    data: list[Version] = Field(
        description="Its versions, by language, then validity start, then observation."
    )
    unapplied_effects: list[UnappliedEffect] = Field(description=UNAPPLIED_EFFECTS)
    missing_versions: list[MissingVersion] = Field(description=ALL_MISSING_VERSIONS)


class ProvisionDocument(BaseModel):
    """One provision of the version valid on a date."""

    work: Work = Field(description="The work.")
    as_of: date = Field(description="The date the text is valid on.")
    language: str = Field(description="The language of the text, ISO 639-1.")
    version: Version = Field(description="The version valid on `as_of`.")
    provision: Provision = Field(description="The provision.")
    unapplied_effects: list[UnappliedEffect] = Field(description=UNAPPLIED_EFFECTS)
    missing_versions: list[MissingVersion] = Field(description=MISSING_VERSIONS)

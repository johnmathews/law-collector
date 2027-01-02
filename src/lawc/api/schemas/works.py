"""A work as of a date, its versions, and one provision (docs/api.md §7.4)."""

from datetime import date

from pydantic import BaseModel, Field

from lawc.api.schemas.common import (
    ALL_MISSING_VERSIONS,
    LIST_OF_TODAY,
    MISSING_VERSIONS,
    NEWEST_UNAPPLIED_EFFECTS,
    UNAPPLIED_EFFECTS,
    UNAPPLIED_EFFECTS_TOTAL,
    MissingVersion,
    UnappliedEffect,
    Version,
    Work,
)
from lawc.vocabulary import ProvisionKind, ProvisionState

KIND = (
    "What the provision is, where one document mixes them: `rule`, `guidance`, "
    "`evidential_provision` or `other`. Null when the class of the document says it."
)
PROVISION_EXTENT = (
    "Where the provision applies, when its source says so for this provision: codes as in the "
    "version's `extent`. Null when the version's extent applies."
)
PROVISION_STATE = (
    "The source's mark on the provision: `not_in_force` when it is in the text and not in force "
    "on that day. Null without a mark."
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
    kind: ProvisionKind | None = Field(description=KIND)
    extent: list[str] | None = Field(description=PROVISION_EXTENT)
    source_changed_on: date | None = Field(
        description="The day the source last changed this provision, by the source's own date; "
        "null when the source gives none for it."
    )
    state: ProvisionState | None = Field(description=PROVISION_STATE)


class WorkDocument(BaseModel):
    """A work's text as of a date, in one language."""

    work: Work = Field(description="The work.")
    as_of: date = Field(description="The date the text is valid on.")
    language: str = Field(description="The language of the text, ISO 639-1.")
    version: Version = Field(description="The version valid on `as_of`.")
    provisions: list[Provision] = Field(description="Its provisions, in document order.")
    unapplied_effects: list[UnappliedEffect] = Field(description=UNAPPLIED_EFFECTS)
    unapplied_effects_total: int = Field(description=UNAPPLIED_EFFECTS_TOTAL)
    missing_versions: list[MissingVersion] = Field(description=MISSING_VERSIONS)


class VersionList(BaseModel):
    """Every version of a work still served."""

    work: Work = Field(description="The work.")
    data: list[Version] = Field(
        description="Its versions, by language, then validity start, then observation."
    )
    unapplied_effects: list[UnappliedEffect] = Field(
        description="The newest three amendments in each language shown that the source knows of "
        f"and has not put in the text yet. {LIST_OF_TODAY} `GET /v1/works/{{id}}` gives all of a "
        "language."
    )
    unapplied_effects_total: int = Field(
        description="How many amendments the source knows of and has not put in the text yet, in "
        "all languages shown together."
    )
    missing_versions: list[MissingVersion] = Field(description=ALL_MISSING_VERSIONS)


class ProvisionDocument(BaseModel):
    """One provision of the version valid on a date."""

    work: Work = Field(description="The work.")
    as_of: date = Field(description="The date the text is valid on.")
    language: str = Field(description="The language of the text, ISO 639-1.")
    version: Version = Field(description="The version valid on `as_of`.")
    provision: Provision = Field(description="The provision.")
    unapplied_effects: list[UnappliedEffect] = Field(description=NEWEST_UNAPPLIED_EFFECTS)
    unapplied_effects_total: int = Field(description=UNAPPLIED_EFFECTS_TOTAL)
    missing_versions: list[MissingVersion] = Field(description=MISSING_VERSIONS)

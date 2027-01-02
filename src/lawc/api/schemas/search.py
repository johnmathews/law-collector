"""Full-text search hits (docs/api.md §7.8)."""

from datetime import date

from pydantic import BaseModel, Field

from lawc.api.schemas.common import (
    NEWEST_MISSING_VERSION,
    NEWEST_UNAPPLIED_EFFECTS,
    UNAPPLIED_EFFECTS_TOTAL,
    MissingVersion,
    UnappliedEffect,
    Version,
    Work,
)
from lawc.api.schemas.works import KIND, PROVISION_EXTENT, PROVISION_STATE
from lawc.vocabulary import ProvisionKind, ProvisionState


class HitProvision(BaseModel):
    """The provision a hit is in."""

    path: str = Field(description="Its path; read it whole at the hit's `url`.")
    number: str | None = Field(description="Its number, if it has one.")
    heading: str | None = Field(description="Its heading, if it has one.")
    kind: ProvisionKind | None = Field(description=KIND)
    extent: list[str] | None = Field(description=PROVISION_EXTENT)
    state: ProvisionState | None = Field(description=PROVISION_STATE)


class SearchHit(BaseModel):
    """A provision that matches the query, in the version valid on `as_of`."""

    work: Work = Field(description="The work.")
    version: Version = Field(description="The version the provision is in, valid on `as_of`.")
    provision: HitProvision = Field(description="The provision.")
    as_of: date = Field(description="The date the version is valid on.")
    snippet: str = Field(description="An excerpt around the matched words, as plain text.")
    snippet_html: str = Field(
        description="The same excerpt as HTML: the text escaped, the matched words in "
        "`<mark>`, the only markup."
    )
    rank: float = Field(description="How well it matches; higher is better.")
    url: str = Field(description="The provision's endpoint, as of the same date and language.")
    unapplied_effects: list[UnappliedEffect] = Field(description=NEWEST_UNAPPLIED_EFFECTS)
    unapplied_effects_total: int = Field(description=UNAPPLIED_EFFECTS_TOTAL)
    missing_versions: list[MissingVersion] = Field(description=NEWEST_MISSING_VERSION)


class SearchPage(BaseModel):
    """One page of hits, best first."""

    data: list[SearchHit] = Field(description="The hits on this page, best first.")
    has_more: bool = Field(description="Whether another page follows.")
    next_cursor: str | None = Field(
        description="Send it back as `cursor` for the next page; null on the last page."
    )

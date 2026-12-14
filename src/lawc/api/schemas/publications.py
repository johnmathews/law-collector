"""What the official gazettes published on a day (docs/api.md §7.7)."""

from pydantic import BaseModel, Field

from lawc.api.schemas.common import WorkItem


class PublicationPage(BaseModel):
    """One page of publications, by version id."""

    data: list[WorkItem] = Field(
        description="Each published work, with the published version as `version`."
    )
    has_more: bool = Field(description="Whether another page follows.")
    next_cursor: str | None = Field(
        description="Send it back as `cursor` for the next page; null on the last page."
    )

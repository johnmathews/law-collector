"""Provenance: where a document in a response came from, and on what terms (docs/api.md §6).

Every response that carries law text, a work, an expression or a provision, attaches a
`Provenance`: the source and the URL law-collector fetched, when, the SHA-256 of the
bytes it got (the raw snapshot kept in object storage), the source's licence and the
attribution clients must show, and whether a legally authentic version exists and where.

law-collector is a copy. Its text is never the authentic one; `authoritative` repeats
what the source says of its own document, and `authentic_url` links to the authentic
publication when the source names one. Licence and attribution come from the source's
`source.toml`, so they change in one place.

W14 builds it with `Provenance.for_expression(expression, registry[source_key].config)`.
"""

from datetime import datetime
from typing import Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from lawc.collectors.source_config import SourceConfig
from lawc.db.models import Expression


class Licence(BaseModel):
    """The licence a source publishes its data under."""

    model_config = ConfigDict(frozen=True)

    name: str = Field(description="The licence's name, such as `CC0 1.0`.")
    url: str = Field(description="Where the licence's text is published.")

    @classmethod
    def of(cls, config: SourceConfig) -> Self:
        """The licence a source's `source.toml` declares."""
        return cls(name=config.licence.name, url=config.licence.url)


class Provenance(BaseModel):
    """Where this document came from, when, and on what terms.

    law-collector's copy is never the authentic text: for legal certainty, rely on the
    authentic version the source designates (`authentic_url`, when there is one).
    """

    model_config = ConfigDict(frozen=True)

    source: str = Field(
        description="The key of the source the document came from, such as `nl_bwb`. "
        "`GET /v1/sources` describes each source."
    )
    source_url: str = Field(description="The URL law-collector fetched the document from.")
    retrieved_at: AwareDatetime = Field(
        description="When law-collector fetched the document (UTC, RFC 3339)."
    )
    sha256: str = Field(
        pattern=r"^[0-9a-f]{64}$",
        description="SHA-256 (lowercase hex) of the exact bytes fetched from `source_url`; "
        "law-collector keeps those bytes, so the copy can be checked against them.",
    )
    licence: Licence = Field(description="The licence the source publishes the document under.")
    attribution: str = Field(
        description="The attribution the source asks for. Show it wherever the text is shown."
    )
    authoritative: bool = Field(
        description="Whether the source declares its own document legally authentic. Even "
        "then, law-collector's copy is not: follow `authentic_url`."
    )
    authentic_url: str | None = Field(
        description="The legally authentic publication (an official journal, say), when the "
        "source names one; null otherwise."
    )

    @classmethod
    def for_expression(cls, expression: Expression, config: SourceConfig) -> Self:
        """The provenance of one expression (version) from the source `config` describes."""
        retrieved_at: datetime = expression.retrieved_at
        return cls(
            source=config.key,
            source_url=expression.source_url,
            retrieved_at=retrieved_at,
            sha256=expression.raw_sha256,
            licence=Licence.of(config),
            attribution=config.licence.attribution,
            authoritative=expression.authoritative,
            authentic_url=expression.authentic_url,
        )

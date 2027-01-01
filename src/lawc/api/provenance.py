"""Provenance: where a document in a response came from, and on what terms (docs/api.md §6).

Every response that carries law text, a work, an expression or a provision, attaches a
`Provenance`: the source and the URL law-collector fetched, when, the SHA-256 of the
bytes it got (the raw snapshot kept in object storage), the source's licence and the
attribution clients must show, and the publication with legal force, when there is one.

`authoritative` repeats what the source says of its own document, and `authentic_url`
links to the publication with legal force when the source names one. Licence and
attribution come from the source's `source.toml`, so they change in one place.

`integrity` says whether the bytes matched the hash the source declared for them (W34):
`verified`, `unverified` (the source's declared size and hash both describe another,
older file: a stale record) or `none` (nothing was declared, or the copy was collected
before the check was recorded). It is read from `expression.source_metadata["integrity"]`.

W14 builds it with `Provenance.for_expression(expression, registry[source_key].config)`.
"""

from datetime import datetime
from typing import Any, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from lawc.collectors.source_config import SourceConfig
from lawc.db.models import Expression
from lawc.product import PRODUCT

IntegrityStatus = Literal["verified", "unverified", "none"]


def integrity_of(source_metadata: dict[str, Any] | None) -> IntegrityStatus:
    """The integrity status an expression's `source_metadata` records; `none` if none."""
    record = (source_metadata or {}).get("integrity")
    status = record.get("status") if isinstance(record, dict) else None
    if status == "verified":
        return "verified"
    if status == "unverified":
        return "unverified"
    return "none"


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

    `source_url` and `sha256` trace the text to the exact file the official source served;
    `authentic_url` links to the publication with legal force, when the source names one.
    """

    model_config = ConfigDict(frozen=True)

    source: str = Field(
        description="The key of the source the document came from, such as `nl_bwb`. "
        "`GET /v1/sources` describes each source."
    )
    source_url: str = Field(description=f"The URL {PRODUCT} fetched the document from.")
    retrieved_at: AwareDatetime = Field(
        description=f"When {PRODUCT} fetched the document (UTC, RFC 3339)."
    )
    sha256: str = Field(
        pattern=r"^[0-9a-f]{64}$",
        description="SHA-256 (lowercase hex) of the exact bytes fetched from `source_url`; "
        f"{PRODUCT} keeps those bytes, so the copy can be checked against them.",
    )
    licence: Licence = Field(description="The licence the source publishes the document under.")
    attribution: str = Field(
        description="The attribution the source asks for. Show it wherever the text is shown."
    )
    authoritative: bool = Field(
        description="Whether the source gives its own publication legal force: true for an "
        "act in the Official Journal, for example, and false for a consolidated text, which "
        "its publisher provides for information."
    )
    authentic_url: str | None = Field(
        description="A link to the publication with legal force (an official journal, say), "
        "when the source names one; null otherwise."
    )
    integrity: IntegrityStatus = Field(
        description="Whether the fetched bytes matched the hash the source declared for "
        "them: `verified` (they did); `unverified` (the source declared a hash and a size, "
        "and the file it serves matches neither: its record is stale, describing an older "
        "rendering of the file, so the text is what the source serves now but no declared "
        "hash vouches for it); `none` (the source declares no hash, or this copy was "
        f"collected before {PRODUCT} recorded the check)."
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
            integrity=integrity_of(expression.source_metadata),
        )

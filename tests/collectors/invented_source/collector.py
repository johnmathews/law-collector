"""The reader of an invented portal with one list of files, each of plain text."""

from collections.abc import AsyncIterator, Sequence
from datetime import datetime
from typing import Any

from lawc.collectors.base import (
    BaseCollector,
    DocRef,
    NormalizedDocument,
    ParseError,
    RawSnapshot,
    Route,
)

from .second_reading import CHECKS

HOST = "api.example.invalid"


class InventedCollector(BaseCollector):
    checks = CHECKS

    def routes(self) -> Sequence[Route]:
        return (Route(name="list", description="every act, one a line", hosts=(HOST,)),)

    async def discover(self, since: datetime, *, route: str | None = None) -> AsyncIterator[DocRef]:
        self.route(route)
        listed = await self.http.get(self.config.endpoint("changes"))
        for name in listed.require_body().decode().split():
            yield DocRef(native_id=name, url=f"https://{HOST}/{name}.txt", route="list")

    def declared_schema_version(self, raw: RawSnapshot) -> str | None:
        return "plain-1" if raw.body.startswith(b"ACT:") else None

    def parse(self, raw: RawSnapshot) -> NormalizedDocument:
        if self.declared_schema_version(raw) is None:
            msg = "no act"
            raise ParseError(msg)
        head, _, text = raw.body.decode().partition("\n\n")
        fields = dict(line.split(": ", 1) for line in head.splitlines())
        units: list[dict[str, Any]] = []
        for block in text.split("\n\n"):
            title, *lines = block.strip().splitlines()
            kind, number, heading = title.split(" ", 2)
            shown, state = [], "CURRENT WORDING"
            for line in lines:
                if line in {"CURRENT WORDING", "EARLIER WORDING", "COMING WORDING", "TABLE"}:
                    state = line
                elif state in {"CURRENT WORDING", "TABLE"}:
                    shown.append(line)
            path = f"{kind.lower()}{number}"
            text_shown = "\n".join(shown)
            units.append({"path": path, "number": number, "heading": heading, "text": text_shown})
        return NormalizedDocument.model_validate(
            {
                "work": {
                    "jurisdiction": self.config.jurisdiction,
                    "native_id": fields["ACT"],
                    "type": "act",
                },
                "expression": {
                    "language": "en",
                    "title": fields["TITLE"],
                    "valid_from": fields["FROM"],
                    "source_declared": True,
                    "authoritative": False,
                    "source_url": raw.source_url,
                    "retrieved_at": raw.retrieved_at,
                    "raw_sha256": raw.sha256,
                    "source_format": "plain-text",
                    "schema_version": "plain-1",
                },
                "provisions": units,
            }
        )

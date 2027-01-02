"""The template_source collector: discover, fetch, a pure parse, and its routes.

This starting point reads a small JSON API: a change feed listing added and withdrawn
documents, and one JSON file per document. Replace each part with the source's own
interface. Keep `parse` pure: no network, no database, no clock and no randomness, so
every repair can be replayed offline against `fixtures/`.
"""

import json
import re
from collections.abc import AsyncIterator, Sequence
from datetime import datetime
from typing import Any
from urllib.parse import urlencode

from lawc.collectors.base import (
    BaseCollector,
    DocRef,
    DocRefKind,
    NormalizedDocument,
    ParseError,
    RawSnapshot,
    Route,
)

from .second_reading import CHECKS

HOST = "api.example.invalid"
SOURCE_FORMAT = "template-json"
_DELETED = re.compile(r"<del>.*?</del>", re.DOTALL)
_INSERTED = re.compile(r"</?ins>")


class TemplateSourceCollector(BaseCollector):
    checks = CHECKS  # a file with a mark that is not in its list is not published

    def routes(self) -> Sequence[Route]:
        # Primary route first. Add the fallbacks the source offers (an SRU query, a
        # manifest sweep). A route that reads web pages needs a person's decision first
        # (ADR-0022). Mark a route backfill=True and override `backfill` if it reaches far
        # back in history.
        return (Route(name="changes", description="the daily change feed", hosts=(HOST,)),)

    async def discover(self, since: datetime, *, route: str | None = None) -> AsyncIterator[DocRef]:
        self.route(route)  # refuses an unknown route name
        query = urlencode({"since": since.isoformat()})
        fetched = await self.http.get(f"{self.config.endpoint('changes')}?{query}")
        feed = json.loads(fetched.require_body())
        for item in feed["items"]:
            if item["action"] == "withdrawn":
                # Withdrawals become tombstones (F6). They are never fetched.
                yield DocRef(native_id=item["id"], kind=DocRefKind.WITHDRAWN, route="changes")
            else:
                yield DocRef(native_id=item["id"], url=item["url"], route="changes")

    def declared_schema_version(self, raw: RawSnapshot) -> str | None:
        try:
            schema = json.loads(raw.body).get("schema")
        except (json.JSONDecodeError, AttributeError):
            return None
        return schema if isinstance(schema, str) else None

    def parse(self, raw: RawSnapshot) -> NormalizedDocument:
        try:
            data: dict[str, Any] = json.loads(raw.body)
        except json.JSONDecodeError as error:
            msg = f"not JSON: {error}"
            raise ParseError(msg) from error
        schema = data.get("schema")
        if schema not in self.config.schema_versions:
            msg = f"unknown schema version {schema!r}"
            raise ParseError(msg)
        return NormalizedDocument.model_validate(
            {
                "work": {
                    "jurisdiction": self.config.jurisdiction,
                    "native_id": data["id"],
                    "type": "act",
                },
                "expression": {
                    "native_id": data.get("version"),
                    "language": data["language"],
                    "title": data.get("title"),
                    "valid_from": data["valid_from"],
                    "valid_to": data.get("valid_to"),
                    "source_declared": True,  # False if `valid_from` is not stated in the file
                    "authoritative": False,
                    "source_url": raw.source_url,
                    "retrieved_at": raw.retrieved_at,
                    "raw_sha256": raw.sha256,
                    "source_format": SOURCE_FORMAT,
                    "schema_version": schema,
                },
                "provisions": [
                    {
                        "path": f"art{article['number']}",
                        "number": article["number"],
                        "heading": article.get("heading"),
                        "text": _INSERTED.sub("", _DELETED.sub("", article["text"])),
                    }
                    for article in data["articles"]
                ],
            }
        )

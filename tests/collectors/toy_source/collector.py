"""The toy collector: a change feed with withdrawals, two schema versions, a backfill."""

import json
import re
from collections.abc import AsyncIterator, Sequence
from datetime import date, datetime
from typing import Any
from urllib.parse import urlencode

from lawc.collectors.base import (
    BaseCollector,
    DocRef,
    DocRefKind,
    KnownVersion,
    NormalizedDocument,
    ParseError,
    RawSnapshot,
    Route,
)

from .second_reading import CHECKS

HOST = "toy.example.test"
_INNERMOST = re.compile(r"\{\{(\w+):((?:(?!\{\{|\}\}).)*)\}\}", re.DOTALL)
_WORDING = re.compile(r"\{\{(before|since) ([\d-]+):((?:(?!\{\{|\}\}).)*)\}\}", re.DOTALL)


def _of_the_day(text: str, day: str) -> str:
    """The text with one of each two wordings: the one that holds on that day."""

    def chosen(found: re.Match[str]) -> str:
        is_old = day < found[2]  # both as YYYY-MM-DD
        return found[3] if is_old == (found[1] == "before") else ""

    return _WORDING.sub(chosen, text)


def _without_marks(text: str) -> str:
    """The text in force. A mark that nobody knows is shown as text, without a word: that is the
    fault which `checks` are there to stop."""
    while found := _INNERMOST.search(text):
        kept = "" if found[1] == "del" else found[2]
        text = text[: found.start()] + kept + text[found.end() :]
    return text


class ToyCollector(BaseCollector):
    checks = CHECKS

    def routes(self) -> Sequence[Route]:
        return (
            Route(name="changes", description="the daily change feed", hosts=(HOST,)),
            Route(
                name="all",
                description="the full listing, by date",
                hosts=(HOST,),
                backfill=True,
            ),
        )

    async def discover(self, since: datetime, *, route: str | None = None) -> AsyncIterator[DocRef]:
        chosen = self.route(route)
        if chosen.name == "changes":
            url = f"{self.config.endpoint('changes')}?{urlencode({'since': since.isoformat()})}"
        else:
            query = {"from": since.date().isoformat(), "to": "9999-12-31"}
            url = f"{self.config.endpoint('all')}?{urlencode(query)}"
        async for ref in self._feed(url, chosen.name):
            yield ref

    async def backfill(
        self, start: date, end: date, *, route: str | None = None
    ) -> AsyncIterator[DocRef]:
        query = {"from": start.isoformat(), "to": end.isoformat()}
        async for ref in self._feed(f"{self.config.endpoint('all')}?{urlencode(query)}", "all"):
            yield ref

    async def _feed(self, url: str, route: str) -> AsyncIterator[DocRef]:
        fetched = await self.http.get(url)
        feed = json.loads(fetched.require_body())
        for item in feed["items"]:
            if item["action"] == "withdrawn":
                yield DocRef(
                    native_id=item["id"],
                    kind=DocRefKind.WITHDRAWN,
                    route=route,
                    note=item.get("reason"),
                )
            else:
                yield DocRef(
                    native_id=item.get("work", item["id"]),
                    url=item["url"],
                    expression_native_id=item.get("version"),
                    language=item.get("language"),
                    hints={key: item[key] for key in ("starts", "name") if key in item},
                    sha256=item.get("sha256"),
                    source_modified=item.get("modified"),
                    route=route,
                )

    def version_of(self, ref: DocRef) -> KnownVersion | None:
        starts, name = ref.hints.get("starts"), ref.hints.get("name")
        if not isinstance(starts, str):
            return None
        return KnownVersion(date.fromisoformat(starts), name if isinstance(name, str) else None)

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
        if schema == "toy-1":
            articles = data["articles"]
        elif schema == "toy-2":
            articles = [
                {"number": s["nr"], "heading": s.get("kop"), "text": s["body"]}
                for s in data["sections"]
            ]
        else:
            msg = f"unknown toy schema {schema!r}"
            raise ParseError(msg)
        return NormalizedDocument.model_validate(
            {
                "work": {
                    "jurisdiction": "XX",
                    "native_id": data["id"],
                    "type": data.get("type", "act"),
                    "aliases": [
                        {"scheme": scheme, "value": value}
                        for scheme, value in sorted(data.get("aliases", {}).items())
                    ],
                },
                "expression": {
                    "native_id": data.get("version"),
                    "language": data["language"],
                    "title": data.get("title"),
                    "valid_from": data["valid_from"],
                    "valid_to": data.get("valid_to"),
                    "efficacy_from": data.get("efficacy_from"),
                    "efficacy_to": data.get("efficacy_to"),
                    "published_on": data.get("published_on"),
                    "gazette_ref": data.get("gazette"),
                    "source_declared": True,
                    "authoritative": data.get("authoritative", False),
                    "authentic_url": data.get("authentic_url"),
                    "source_url": raw.source_url,
                    "retrieved_at": raw.retrieved_at,
                    "raw_sha256": raw.sha256,
                    "source_format": "toy-json",
                    "schema_version": schema,
                },
                "provisions": [
                    {
                        "path": f"art{article['number']}",
                        "number": article["number"],
                        "heading": article.get("heading"),
                        "text": _without_marks(_of_the_day(article["text"], data["valid_from"])),
                    }
                    for article in articles
                ],
            }
        )

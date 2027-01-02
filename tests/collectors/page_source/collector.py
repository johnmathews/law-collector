"""The reader of an invented gazette with web pages for files. It makes a tree of each page."""

import re
from collections.abc import AsyncIterator, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from html.parser import HTMLParser

from lawc.collectors.base import (
    BaseCollector,
    DocRef,
    NormalizedDocument,
    ParseError,
    RawSnapshot,
    Route,
    WebPageError,
)
from lawc.collectors.marks import day_of

from .second_reading import CHECKS

HOST = "pages.example.invalid"
_CHARSET = re.compile(rb'<meta charset="([\w-]+)"')
_LAYOUT = re.compile(rb'<meta name="layout" content="([\w-]+)"')
_EMPTY = {"br", "meta"}
_LINES = {"p", "td", "br"}


@dataclass(slots=True)
class _Element:
    name: str
    attributes: dict[str, str]
    inside: list["_Element | str"] = field(default_factory=list)

    def every(self, name: str) -> Iterator["_Element"]:
        for child in self.inside:
            if isinstance(child, _Element):
                if child.name == name:
                    yield child
                yield from child.every(name)


class _Tree(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.root = _Element("", {})
        self._open = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        element = _Element(tag, {name: value or "" for name, value in attrs})
        self._open[-1].inside.append(element)
        if tag not in _EMPTY:
            self._open.append(element)

    def handle_endtag(self, tag: str) -> None:
        if tag in [element.name for element in self._open]:
            while self._open.pop().name != tag:
                pass

    def handle_data(self, data: str) -> None:
        self._open[-1].inside.append(data)


def _holds(element: _Element, on: date) -> bool:
    """Whether a wording holds on that day. One whose day nobody decided is not there yet."""
    said = element.attributes.get("data-day", "")
    day = date.max if said == "undecided" else date.fromisoformat(said)
    return on < day if element.attributes["class"] == "until" else on >= day


def _text(element: _Element, on: date) -> str:
    """What we show of an element on that day."""
    kind = element.attributes.get("class")
    if kind == "deleted" or (kind in {"until", "from"} and not _holds(element, on)):
        return ""
    if element.name == "sup" and next(element.every("a"), None):
        return ""  # the number of a footnote
    inside = [
        child if isinstance(child, str) else _text(child, on)
        for child in element.inside
        if isinstance(child, str) or child.name != "h2"
    ]
    before, after = "^" * (element.name == "sup"), " " * (element.name in _LINES)
    return before + "".join(inside) + after


class PageCollector(BaseCollector):
    checks = CHECKS

    def routes(self) -> Sequence[Route]:
        return (Route(name="list", description="every act, one a line", hosts=(HOST,)),)

    async def discover(self, since: datetime, *, route: str | None = None) -> AsyncIterator[DocRef]:
        self.route(route)
        listed = await self.http.get(self.config.endpoint("list"))
        for name in listed.require_body().decode().split():
            yield DocRef(native_id=name, url=f"https://{HOST}/{name}", route="list")

    def declared_schema_version(self, raw: RawSnapshot) -> str | None:
        found = _LAYOUT.search(raw.body)
        return found[1].decode() if found else None

    def parse(self, raw: RawSnapshot) -> NormalizedDocument:
        charset = _CHARSET.search(raw.body)
        tree = _Tree()
        tree.feed(raw.body.decode(charset[1].decode() if charset else "utf-8"))
        page = tree.root
        # A sign that it is a page for people. That something of an act is missing is no such sign:
        # the portal can have changed its pages.
        if any(body.attributes.get("class") == "notice" for body in page.every("body")):
            msg = f"a page for people: {' '.join(_text(page, date.max).split())[:80]!r}"
            raise WebPageError(msg)
        said = {e.attributes.get("name"): e.attributes.get("content") for e in page.every("meta")}
        number, first = said.get("number"), said.get("in-force")
        if number is None or said.get("layout") not in self.config.schema_versions:
            msg = "the page has no number of an act, or another layout"
            raise ParseError(msg)
        on = day_of(
            date.fromisoformat(first) if first else None,
            raw.retrieved_at,
            source_declared=first is not None,
            timezone=self.config.schedule.timezone,
        )
        provisions = []
        for section in page.every("section"):
            heading = "".join(_text(h2, on) for h2 in section.every("h2"))
            unit, _, title = heading.partition(" ")
            text = " ".join(_text(section, on).split())
            provisions.append({"path": f"s{unit}", "number": unit, "heading": title, "text": text})
        return NormalizedDocument.model_validate(
            {
                "work": {"jurisdiction": "XX", "native_id": number, "type": "act"},
                "expression": {
                    "language": "en",
                    "title": "".join(_text(h1, on) for h1 in page.every("h1")),
                    "valid_from": on,
                    "source_declared": first is not None,
                    "authoritative": False,
                    "source_url": raw.source_url,
                    "retrieved_at": raw.retrieved_at,
                    "raw_sha256": raw.sha256,
                    "source_format": "html",
                    "schema_version": said["layout"],
                },
                "provisions": provisions,
            }
        )

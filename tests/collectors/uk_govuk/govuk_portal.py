"""A made-up GOV.UK in the shape of the real one (docs/sources/uk-govuk.md §3). No text is real."""

import hashlib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2

NOW = datetime.now(UTC)
LONG_AGO = NOW - timedelta(days=400)
TYPE = "content_store_document_type"
WITH_LIST = {"statutory_guidance", "regulation", "consultation", "detailed_guide"}
"""These have a list of attachments also when it is empty."""
FILES = "https://assets.publishing.service.gov.uk"


def html(path: str) -> dict[str, Any]:
    """An attachment that is a page of its own, as its parent names it."""
    return {"attachment_type": "html", "id": "1", "title": "Made up", "url": path}


def pdf(name: str, size: int | None = 1000, kind: str = "application/pdf") -> dict[str, Any]:
    """A file. The ones of a CMA case have no `file_size`."""
    url = f"{FILES}/media/{name}"
    sized = {} if size is None else {"file_size": size}
    return {"attachment_type": "file", "content_type": kind, "title": name, "url": url} | sized


@dataclass
class Document:
    """One content item. `listed` says whether the search has it: an attachment is not there."""

    path: str
    type: str = "hmrc_manual_section"
    updated: datetime = LONG_AGO
    body: str = "<p>Made up.</p>"
    attachments: list[dict[str, Any]] = field(default_factory=list)
    withdrawn: bool = False
    listed: bool = True
    listed_updated: datetime | None = None
    """What the search says, when it is not what the document says."""
    translations: int = 0
    details: dict[str, Any] = field(default_factory=dict)
    """Over the usual ones."""

    def row(self, fields: list[str]) -> dict[str, Any]:
        """As the search lists it: the fields that were asked for, and some that always come."""
        known = {
            "link": self.path,
            "updated_at": (self.listed_updated or self.updated).isoformat(timespec="milliseconds"),
            "public_timestamp": LONG_AGO.isoformat(timespec="seconds"),
            TYPE: self.type,
            "is_withdrawn": self.withdrawn,
        }
        always = {"index": "govuk", "es_score": None, "_id": self.path, "document_type": "edition"}
        return {name: known[name] for name in fields} | always

    def item(self) -> dict[str, Any]:
        details: dict[str, Any] = {"body": self.body}
        if self.attachments or self.type in WITH_LIST:
            details["attachments"] = self.attachments
        languages = ["en", *["cy", "fr"][: self.translations]]
        return {
            "base_path": self.path,
            "content_id": "00000000-0000-0000-0000-000000000000",
            "details": details | self.details,
            "document_type": self.type,
            "links": {"available_translations": [{"locale": each} for each in languages]},
            "locale": "en",
            "public_updated_at": LONG_AGO.isoformat(timespec="seconds"),
            "schema_name": self.type,
            "title": "Made up",
            "updated_at": self.updated.isoformat(timespec="seconds"),
            "withdrawn_notice": {"explanation": "<p>Old.</p>"} if self.withdrawn else {},
        }


def redirect(path: str) -> httpx2.Response:
    """A document that moved: a 200 without a text."""
    to = {"destination": "/elsewhere", "path": path, "type": "exact"}
    item = {"base_path": path, "details": {}, "document_type": "redirect", "redirects": [to]}
    return httpx2.Response(200, json=item | {"updated_at": LONG_AGO.isoformat()})


def not_there(status: int = 404) -> httpx2.Response:
    page = "<!DOCTYPE html><html><head><title>Page not found - GOV.UK</title></head></html>"
    return httpx2.Response(status, text=page, headers={"Content-Type": "text/html; charset=utf-8"})


@dataclass
class GovUk:
    """The search and the content API."""

    documents: dict[str, Document] = field(default_factory=dict)
    answers: dict[str, httpx2.Response] = field(default_factory=dict)
    """What a document's path answers in place of the usual."""
    pages: Callable[[int, int, dict[str, Any]], Any] | None = None
    """Changes an answer of the search: it gets the page's number, from 1 on over all lists, its
    `start` and its JSON, and gives other JSON or a response."""
    before_page: Callable[[int], None] | None = None
    not_counted: int = 0
    """So many more the search counts in its total than it lists."""
    asked: list[str] = field(default_factory=list)
    """Each document's path, in the order in which it came."""
    lists: list[httpx2.URL] = field(default_factory=list)
    accepts: set[str | None] = field(default_factory=set)
    unchanged: int = 0
    files: dict[str, bytes] = field(default_factory=dict)
    """What the file server has, by whole address."""
    file_answers: dict[str, httpx2.Response] = field(default_factory=dict)
    """What it answers in place of the usual."""
    files_asked: list[str] = field(default_factory=list)
    order: list[str] = field(default_factory=list)
    """Each document's path and each file's address, in the order in which they came."""
    files_sent: list[str] = field(default_factory=list)
    """The files that went over the line: not those that had not changed."""
    file_accepts: set[str | None] = field(default_factory=set)

    def file(self, name: str, holds: bytes | None = None, **more: Any) -> dict[str, Any]:
        """A file that the server has, as the document that holds it names it."""
        holds = f"%PDF-1.7 {name}".encode() if holds is None else holds
        named = pdf(name, **({"size": len(holds)} | more))
        self.files[named["url"]] = holds
        return named

    def add(self, path: str, type_: str = "hmrc_manual_section", **more: Any) -> Document:
        made = self.documents[path] = Document(path, type_, **more)
        return made

    async def handle(self, request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "assets.publishing.service.gov.uk":
            return self.send_file(request)
        assert (request.method, request.url.host) == ("GET", "www.gov.uk")
        self.accepts.add(request.headers.get("Accept"))
        if request.url.path == "/api/search.json":
            return self.search(request.url)
        path = request.url.path.removeprefix("/api/content")
        assert path != request.url.path, request.url
        assert not request.url.query
        self.asked.append(path)
        self.order.append(path)
        instead = self.answers.get(path)
        if instead is not None:
            headers = {"Content-Type": instead.headers.get("Content-Type", "application/json")}
            return httpx2.Response(instead.status_code, content=instead.content, headers=headers)
        document = self.documents.get(path)
        if document is None:
            return not_there()
        etag = f'W/"{document.updated.isoformat()}"'
        if request.headers.get("If-None-Match") == etag:
            self.unchanged += 1
            return httpx2.Response(304, headers={"ETag": etag})
        return httpx2.Response(200, json=document.item(), headers={"ETag": etag})

    def send_file(self, request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        assert request.method == "GET"
        self.file_accepts.add(request.headers.get("Accept"))
        self.files_asked.append(url)
        self.order.append(url)
        instead = self.file_answers.get(url)
        if instead is not None:
            headers = {k: v for k, v in instead.headers.items() if k != "content-length"}
            return httpx2.Response(instead.status_code, content=instead.content, headers=headers)
        holds = self.files.get(url)
        if holds is None:
            return httpx2.Response(404, json={"_response_info": {"status": "not found"}})
        etag = f'"{hashlib.sha256(holds).hexdigest()[:16]}"'
        if request.headers.get("If-None-Match") == etag:
            return httpx2.Response(304, headers={"ETag": etag})
        self.files_sent.append(url)
        headers = {"ETag": etag, "Content-Type": "application/pdf"}
        return httpx2.Response(200, content=holds, headers=headers)

    def search(self, url: httpx2.URL) -> httpx2.Response:
        self.lists.append(url)
        number = len(self.lists)
        if self.before_page is not None:
            self.before_page(number)
        asked = url.params
        start, count = int(asked["start"]), int(asked["count"])
        if count > 1500:
            return httpx2.Response(422, text="<html>count is too high</html>")
        types = asked.get_list(f"filter_{TYPE}[]")
        withdrawn = asked.get("debug") == "include_withdrawn"
        found = [
            each
            for each in self.documents.values()
            if each.listed and each.type in types and (withdrawn or not each.withdrawn)
        ]
        fields = asked["fields"].split(",")
        page: Any = {
            "results": [each.row(fields) for each in found[start : start + count]],
            "total": len(found) + self.not_counted,
            "start": start,
            "aggregates": {},
        }
        if self.pages is not None:
            page = self.pages(number, start, page)
        return page if isinstance(page, httpx2.Response) else httpx2.Response(200, json=page)


FEWEST = {"hmrc_manual": 1, "hmrc_manual_section": 2, "statutory_guidance": 1, "regulation": 0}
MANUAL = "/hmrc-internal-manuals/cars"
SECTIONS = [f"{MANUAL}/cars{n}" for n in (1, 2, 3)]
GUIDANCE = "/government/publications/towing"
PAGE = f"{GUIDANCE}/towing-code"
OLD = "/government/publications/old-code"
WHOLE = [MANUAL, *SECTIONS, GUIDANCE, PAGE, OLD]
"""What a first copy asks, in this order."""

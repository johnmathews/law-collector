"""Fixtures for the eu_cellar tests: CELLAR played back from recordings.

`recorded/` holds responses recorded from the live source on 2026-12-14 with the
project's User-Agent:

- `feed-2026-12-11-p1.xml`: page 1 of the work-level ingestion feed for 2026-12-11,
  **trimmed** from 1,000 entries to 43 entries for 14 works (each kept entry
  byte-identical, in order): five works in scope (two OJ C notices, an OJ L corrigendum
  in German only, two consolidations, one of them notified 17 times and one valid from
  2030), a consolidation without a CELEX, two Council documents out of scope, three
  procurement notices and three digital signatures. `moreEntries` is true, as recorded.
- `sparql-metadata-2026-12-11-p1.json`: the metadata query's answer for the eight
  candidates of that page; `sparql-metadata-sweep-extras.json`: the same for two works
  the sweep found and the page did not; `sparql-sweep-2026-12-11.json`: the sweep of
  2026-12-11, trimmed from 59 rows to those seven works. The rows are the recorded rows,
  re-serialised one per line.

`CellarApi` serves them through an `httpx2.MockTransport`, so no test touches the
network. It answers like CELLAR: the metadata query gets the recorded rows of the works
it names, cut at the query's `LIMIT` as the endpoint cuts them; the sweep pages by key
(the last work URI of the page before); content negotiation answers 303 to the
manifestation (on the same host, over http, as CELLAR does), or 406 when the language or
format does not exist.

Postgres follows the stack convention (plan §10): the fixtures are W3's, loaded by path
through `tests/runs/conftest.py`, so each stack-backed test gets a private migrated
database, skipped when Postgres is down and failing instead under
`LAWC_REQUIRE_STACK=1`. Nothing is shared between tests (xdist-safe).
"""

import importlib.util
import json
import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest

from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.base import FetchStateStore, SourceHttp
from lawc.collectors.eu_cellar.collector import EuCellarCollector
from lawc.collectors.registry import RegisteredSource, load_source_package
from lawc.fetch import Fetcher, ManualClock

TESTS = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
RECORDED = HERE / "recorded"
PACKAGE = TESTS.parent / "src" / "lawc" / "collectors" / "eu_cellar"
FIXTURES = PACKAGE / "fixtures"
HOST = "publications.europa.eu"
CELLAR = f"http://{HOST}/resource/cellar/"
NOW = datetime(2026, 12, 11, 22, 0, tzinfo=UTC)
FIRST = ""  # the sweep key of a first page: no work before it
_IDS = re.compile(r"cellar:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})")
_LIMIT = re.compile(r"LIMIT (\d+)\s*$")
_MIME = {"application/zip;mtype=fmx4": "fmx4", "application/xhtml+xml": "xhtml"}
NOT_FOUND = (
    b"None of the requests returned successfully a redirection. The following exception was "
    b"thrown: [Not found work ['cellar:7091b475-f503-11f1-a9c0-01aa75ed71a1'] + language(s) [eng]]"
)


def _load_runs_conftest() -> ModuleType:
    path = TESTS / "runs" / "conftest.py"
    spec = importlib.util.spec_from_file_location("lawc_tests_eu_cellar_run_fixtures", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_runs = _load_runs_conftest()
postgres_available = _runs.postgres_available
template_database = _runs.template_database
fresh_database_url = _runs.fresh_database_url


def recorded(name: str) -> bytes:
    return (RECORDED / name).read_bytes()


def recorded_rows() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for name in ("sparql-metadata-2026-12-11-p1.json", "sparql-metadata-sweep-extras.json"):
        rows += json.loads(recorded(name))["results"]["bindings"]
    return rows


def sparql_answer(rows: list[dict[str, Any]]) -> bytes:
    return json.dumps({"head": {"vars": []}, "results": {"bindings": rows}}).encode()


def sweep_rows(ids: list[str]) -> bytes:
    rows = [
        {
            "work": {"type": "uri", "value": f"http://{HOST}/resource/cellar/{i}"},
            "modified": {"type": "literal", "value": "2026-12-11T10:00:00.000+01:00"},
        }
        for i in ids
    ]
    return sparql_answer(rows)


EMPTY_SWEEP = sparql_answer([])


def feed_page(entries: list[tuple[str, str, str, list[str]]], *, page: int, more: bool) -> bytes:
    """A feed page in the recorded shape: one `(uuid, updated, type, classes)` per entry."""
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>\n<feed\n'
        '        xmlns:notifReq="http://publications.europa.eu/atom/notificationRequest"\n'
        '        xmlns:notifEntry="http://publications.europa.eu/atom/notificationEntry"\n'
        '        xmlns="http://www.w3.org/2005/Atom">\n'
        "  <title>IngestionNotificationMessagesResponse</title>\n"
        f"  <notifReq:page>{page}</notifReq:page>\n"
        f"  <notifReq:moreEntries>{'true' if more else 'false'}</notifReq:moreEntries>\n"
    ]
    for uuid, updated, kind, classes in entries:
        cls = "".join(
            "<notifEntry:class>http://publications.europa.eu/ontology/cdm#"
            f"{name}</notifEntry:class>"
            for name in classes
        )
        parts.append(
            "  <entry><title>$item.title</title><summary>$item.entrySummary</summary>"
            f"<id>${{item.cellarUri}}_{updated}</id><updated>{updated}</updated>"
            f"<notifEntry:cellarId>cellar:{uuid}</notifEntry:cellarId>"
            '<link href="$item.cellarUri"/>'
            f"<notifEntry:type>{kind}</notifEntry:type>"
            f"<notifEntry:classes>{cls}</notifEntry:classes></entry>\n"
        )
    parts.append("</feed>")
    return "".join(parts).encode()


LAST_PAGE = feed_page([], page=2, more=False)


@dataclass
class CellarApi:
    """CELLAR, scripted. Unknown paths answer 404.

    - `feed`: page number -> body (any start date); an unscripted page is an empty last page.
    - `rows`: the metadata rows the metadata query can answer from.
    - `sweeps`: `(start, after)` -> body for the sweep query, `start` as in the query
      (`2026-12-11T00:00:00+00:00`), `after` the work URI the page starts after (`FIRST`,
      empty, for the first page); unscripted sweeps answer no rows.
    - `files`: `(uuid, language code, format)` -> body, served after a 303.
    - `redirects`: path -> absolute URL to redirect to (a hostile or moved resource).
    """

    feed: dict[int, bytes] = field(default_factory=dict)
    rows: list[dict[str, Any]] = field(default_factory=list)
    sweeps: dict[tuple[str, str], bytes] = field(default_factory=dict)
    files: dict[tuple[str, str, str], bytes] = field(default_factory=dict)
    redirects: dict[str, str] = field(default_factory=dict)
    feed_status: int = 200
    requests: list[httpx2.Request] = field(default_factory=list)

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        path = request.url.path
        if path in self.redirects:
            return httpx2.Response(303, headers={"Location": self.redirects[path]})
        if path == "/webapi/notification/ingestion":
            if self.feed_status != 200:
                return httpx2.Response(self.feed_status, text="unavailable")
            page = int(_params(request).get("page", ["1"])[0])
            return httpx2.Response(
                200, content=self.feed.get(page, LAST_PAGE), headers={"Content-Type": "text/xml"}
            )
        if path == "/webapi/rdf/sparql":
            return self._sparql(request)
        if path.startswith("/resource/cellar/"):
            return self._content(request, path.removeprefix("/resource/cellar/"))
        return httpx2.Response(404)

    def _sparql(self, request: httpx2.Request) -> httpx2.Response:
        assert request.headers.get("accept") == "application/sparql-results+json"
        query = _params(request)["query"][0]
        if "?work ?k ?v WHERE" in query:  # the metadata query
            wanted = set(_IDS.findall(query))
            rows = [r for r in self.rows if r["work"]["value"].rsplit("/", 1)[1] in wanted]
            if limit := _LIMIT.search(query):  # cut at the LIMIT, as the endpoint does
                rows = rows[: int(limit.group(1))]
            return httpx2.Response(200, content=sparql_answer(rows))
        start = re.search(r'\?modified >= "([^"]+)"', query)
        after = re.search(r'FILTER\(STR\(\?work\) > "([^"]+)"\)', query)
        assert start is not None, query
        key = (start.group(1), after.group(1) if after else FIRST)
        return httpx2.Response(200, content=self.sweeps.get(key, EMPTY_SWEEP))

    def _content(self, request: httpx2.Request, rest: str) -> httpx2.Response:
        if "." in rest:  # a manifestation, reached through the 303
            uuid, _, tail = rest.partition(".")
            for (file_uuid, file_code, file_fmt), body in self.files.items():
                if file_uuid == uuid and tail == _tail(file_code, file_fmt):
                    media = "application/zip" if file_fmt == "fmx4" else "application/xhtml+xml"
                    return httpx2.Response(200, content=body, headers={"Content-Type": media})
            return httpx2.Response(404)
        fmt = _MIME.get(request.headers.get("accept") or "")
        code = (request.headers.get("accept-language") or "").upper()
        if fmt is None or (rest, code, fmt) not in self.files:
            return httpx2.Response(406, content=NOT_FOUND)
        location = f"http://{HOST}/resource/cellar/{rest}.{_tail(code, fmt)}"
        return httpx2.Response(303, headers={"Location": location})

    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self.handle)

    def paths(self) -> list[str]:
        return [request.url.path for request in self.requests]

    def queries(self, marker: str) -> list[str]:
        return [
            _params(r)["query"][0]
            for r in self.requests
            if r.url.path == "/webapi/rdf/sparql" and marker in _params(r)["query"][0]
        ]


def _tail(code: str, fmt: str) -> str:
    sequence = {"ENG": "0006", "NLD": "0018", "DEU": "0004", "FRA": "0008"}.get(code, "0001")
    return f"{sequence}.02/zip" if fmt == "fmx4" else f"{sequence}.03/DOC_1"


def _params(request: httpx2.Request) -> dict[str, list[str]]:
    return parse_qs(urlsplit(str(request.url)).query)


def recorded_day_api() -> CellarApi:
    """CELLAR as recorded for 2026-12-11: the trimmed feed page, its metadata, the sweep."""
    return CellarApi(
        feed={1: recorded("feed-2026-12-11-p1.xml")},
        rows=recorded_rows(),
        sweeps={("2026-12-11T00:00:00+00:00", FIRST): recorded("sparql-sweep-2026-12-11.json")},
    )


@pytest.fixture
def eu_cellar() -> RegisteredSource:
    return load_source_package(PACKAGE)


@pytest.fixture
def day_api() -> CellarApi:
    return recorded_day_api()


@pytest.fixture
def pin_now(monkeypatch: pytest.MonkeyPatch) -> Callable[[datetime], None]:
    """Fix the collector's clock, which ends the feed window."""

    def pin(moment: datetime) -> None:
        monkeypatch.setattr(EuCellarCollector, "now", lambda self: moment)

    pin(NOW)
    return pin


MakeCollector = Callable[..., Any]


@pytest.fixture
def online(eu_cellar: RegisteredSource) -> MakeCollector:
    """`async with online(api) as collector`: a collector whose HTTP is the mock `api`."""

    @asynccontextmanager
    async def make(
        api: CellarApi, state: FetchStateStore | None = None
    ) -> AsyncIterator[EuCellarCollector]:
        store = InMemoryBlobStore()
        async with Fetcher(
            eu_cellar.config.host_policies(), store, transport=api.transport(), clock=ManualClock()
        ) as fetcher:
            collector = eu_cellar.create(SourceHttp(fetcher, store, state))
            assert isinstance(collector, EuCellarCollector)
            yield collector

    return make


class Kit:
    """The helpers above, for test modules (they reach them through the `kit` fixture)."""

    recorded = staticmethod(recorded)
    recorded_rows = staticmethod(recorded_rows)
    sparql_answer = staticmethod(sparql_answer)
    sweep_rows = staticmethod(sweep_rows)
    feed_page = staticmethod(feed_page)
    recorded_day_api = staticmethod(recorded_day_api)
    Api = CellarApi
    cellar_ids = staticmethod(_IDS.findall)
    fixtures = FIXTURES
    host = HOST
    cellar = CELLAR
    first = FIRST


@pytest.fixture
def kit() -> type[Kit]:
    return Kit

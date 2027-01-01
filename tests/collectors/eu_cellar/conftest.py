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

`recorded/sparql-scope-2026-12-17-*` and `recorded/sparql-count-2026-12-17-*` were
recorded on 2026-12-17 for the scoped backfill (W32), through the fetch layer with the
project's User-Agent: small read-only queries, a few seconds apart. The consolidated and
OJ pages are of 13:57 to 14:23 UTC; the checks, the acts pages and the metadata were
recorded again at 14:45 to 14:47 UTC after the acts pattern changed, and the counts at
14:49 UTC. Each `.json` is the endpoint's answer, byte for byte, and the `.rq` next to
it is the exact query sent:

- `check-<part>`: the part's query as `scoped_query` builds it for the window
  2024-12-17 to 2026-12-17, with one `VALUES` line added that restricts `?work` to
  nine candidates: an in-force consolidation (GDPR, `02016R0679-20160504`), a
  consolidation of a repealed act (Directive 95/46/EC, `01995L0046-20031120`), an OJ act
  inside the window (`C/2026/6591`, document of 2026-12-08), one before it but in force
  (Directive (EU) 2023/2413, document of 2023-10-18), an OJ act CELLAR re-ingested on
  2026-12-03 whose document is of 2023-09-20 (`52023AE3043`), an act in force never
  consolidated (Regulation (EU) 2019/23), an act no longer in force (Regulation (EU)
  2019/35), a consolidated act in force (the GDPR, `32016R0679`) and an act in force
  whose one consolidation with a CELEX has no text in Dutch, English, German or French
  (Regulation (EU) 2015/830; `02015R0830-20150529` is in five other languages). Every
  candidate has metadata and text, so a part that leaves one out does so by the
  endpoint's answer.
- `page1-<part>`, `page2-<part>`: the part's first two pages with `LIMIT 3` in place of
  1,000, the second asked after the last work of the first.
- `metadata`: the metadata query's answer for the nine candidates.
- `sparql-count-2026-12-17-<part>` and `-all`: `scope_count_query` for each part and for
  the three together, for the same window: what `lawc count` asked and got.

`CellarApi` serves them through an `httpx2.MockTransport`, so no test touches the
network. It answers like CELLAR: the metadata query gets the recorded rows of the works
it names, cut at the query's `LIMIT` as the endpoint cuts them; the sweep pages by key
(the last work URI of the page before), and so does each part of the scoped backfill
(keyed on the part's pattern); content negotiation answers 303 to the
manifestation (on the same host, over http, as CELLAR does), or 406 when the language or
format does not exist. For a language whose XHTML is several files (format `xhtml-zip` in
`files`), it answers the XHTML request with 300 and a list of the files, and serves them in
one ZIP, as recorded on 2026-12-27.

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
_SCOPED = re.compile(
    r"SELECT DISTINCT \?work \?modified WHERE \{\n(.*)\n  OPTIONAL \{ \?work "
    r"cmr:lastModificationDate \?modified \}",
    re.DOTALL,
)
_COUNT = re.compile(
    r"SELECT \(COUNT\(DISTINCT \?work\) AS \?works\) WHERE \{\n(.*)\n\}$", re.DOTALL
)
PARTIAL = {
    "X-SQL-State": "S1TAT",
    "X-SQL-Message": "RC...: Returning incomplete results, query interrupted by result timeout.",
}
"""Virtuoso's "anytime" answer: a query that hits the endpoint's execution limit answers
HTTP 200 with what it found so far, saying so only in these two headers."""
_MIME = {
    "application/zip;mtype=fmx4": "fmx4",
    "application/xhtml+xml": "xhtml",
    "application/zip;mtype=xhtml": "xhtml-zip",
}
NOT_FOUND = (
    b"None of the requests returned successfully a redirection. The following exception was "
    b"thrown: [Not found work ['cellar:7091b475-f503-11f1-a9c0-01aa75ed71a1'] + language(s) [eng]]"
)
SEVERAL_FILES = (
    b'<html><body><ul><li><a href="http://publications.europa.eu/resource/cellar/'
    b'194b13aa-f23a-4a19-85b5-ef8a4c2e2902.0014.02/DOC_1">DOC_1</a></li></ul></body></html>'
)
"""The shape of CELLAR's 300 answer: a page that links to each file."""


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


def _bindings(body: bytes) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = json.loads(body)["results"]["bindings"]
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


def count_answer(works: int) -> bytes:
    """A COUNT answer, typed as the endpoint types it."""
    integer = "http://www.w3.org/2001/XMLSchema#integer"
    cell = {"type": "literal", "datatype": integer, "value": str(works)}
    return json.dumps(
        {"head": {"vars": ["works"]}, "results": {"bindings": [{"works": cell}]}}
    ).encode()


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
    - `day_sweeps`: `(start, after)` -> body for a sweep of one day, before `sweeps`.
    - `sweep_statuses`: `(start, whether it is of one day)` -> the status of those sweeps.
    - `scoped`: `(pattern, after)` -> body for a page of a scoped backfill part, `pattern`
      the part's `where(start, end)`, `after` as for the sweep; unscripted pages answer
      no rows.
    - `counts`: a COUNT query (`scope_count_query`'s text) -> body; unscripted, a
      part's count is the number of distinct works its scripted pages hold, as the
      endpoint's would be.
    - `sparql_headers`: headers added to every SPARQL answer (`X-SQL-State` for a
      partial answer); `partial_at`: which SPARQL answers, counted from 0 in the order
      served, carry `PARTIAL` (a cut answer that the next try gets whole).
    - `count_statuses`: statuses for the next COUNT requests, one each (503: the
      endpoint failing); a COUNT past the list answers normally.
    - `files`: `(uuid, language code, format)` -> body, served after a 303.
    - `statuses`: `(uuid, Accept)` -> the status that request gets, whatever `files` holds.
    - `redirects`: path -> absolute URL to redirect to (a hostile or moved resource).
    """

    feed: dict[int, bytes] = field(default_factory=dict)
    rows: list[dict[str, Any]] = field(default_factory=list)
    sweeps: dict[tuple[str, str], bytes] = field(default_factory=dict)
    day_sweeps: dict[tuple[str, str], bytes] = field(default_factory=dict)
    sweep_statuses: dict[tuple[str, bool], int] = field(default_factory=dict)
    scoped: dict[tuple[str, str], bytes] = field(default_factory=dict)
    counts: dict[str, bytes] = field(default_factory=dict)
    sparql_headers: dict[str, str] = field(default_factory=dict)
    partial_at: set[int] = field(default_factory=set)
    sparql_served: int = 0
    count_statuses: list[int] = field(default_factory=list)
    files: dict[tuple[str, str, str], bytes] = field(default_factory=dict)
    statuses: dict[tuple[str, str], int] = field(default_factory=dict)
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
        response = self._sparql_answer(request)
        response.headers.update(self.sparql_headers)
        if self.sparql_served in self.partial_at:
            response.headers.update(PARTIAL)
        self.sparql_served += 1
        return response

    def _sparql_answer(self, request: httpx2.Request) -> httpx2.Response:
        assert request.headers.get("accept") == "application/sparql-results+json"
        query = _params(request)["query"][0]
        if counted := _COUNT.search(query):
            if self.count_statuses and (status := self.count_statuses.pop(0)) != 200:
                return httpx2.Response(status, text="unavailable")
            if query in self.counts:
                return httpx2.Response(200, content=self.counts[query])
            pattern = counted.group(1)
            pages = [body for (where, _), body in self.scoped.items() if where == pattern]
            works = {row["work"]["value"] for body in pages for row in _bindings(body)}
            return httpx2.Response(200, content=count_answer(len(works)))
        if "?work ?k ?v WHERE" in query:  # the metadata query
            wanted = set(_IDS.findall(query))
            rows = [r for r in self.rows if r["work"]["value"].rsplit("/", 1)[1] in wanted]
            if limit := _LIMIT.search(query):  # cut at the LIMIT, as the endpoint does
                rows = rows[: int(limit.group(1))]
            return httpx2.Response(200, content=sparql_answer(rows))
        after = re.search(r'FILTER\(STR\(\?work\) > "([^"]+)"\)', query)
        if scoped := _SCOPED.search(query):  # a page of a part of the scoped backfill
            key = (scoped.group(1), after.group(1) if after else FIRST)
            return httpx2.Response(200, content=self.scoped.get(key, EMPTY_SWEEP))
        start = re.search(r'\?modified >= "([^"]+)"', query)
        assert start is not None, query
        key = (start.group(1), after.group(1) if after else FIRST)
        a_day = "?modified < " in query
        if sweep_status := self.sweep_statuses.get((start.group(1), a_day)):
            return httpx2.Response(sweep_status, text="unavailable")
        if a_day and key in self.day_sweeps:
            return httpx2.Response(200, content=self.day_sweeps[key])
        return httpx2.Response(200, content=self.sweeps.get(key, EMPTY_SWEEP))

    def _content(self, request: httpx2.Request, rest: str) -> httpx2.Response:
        if "." in rest:  # a manifestation, reached through the 303
            uuid, _, tail = rest.partition(".")
            for (file_uuid, file_code, file_fmt), body in self.files.items():
                if file_uuid == uuid and tail == _tail(file_code, file_fmt):
                    media = "application/xhtml+xml" if file_fmt == "xhtml" else "application/zip"
                    return httpx2.Response(200, content=body, headers={"Content-Type": media})
            return httpx2.Response(404)
        accept = request.headers.get("accept") or ""
        if status := self.statuses.get((rest, accept)):
            return httpx2.Response(status, content=NOT_FOUND)
        fmt = _MIME.get(accept)
        code = (request.headers.get("accept-language") or "").upper()
        if fmt == "xhtml" and (rest, code, "xhtml-zip") in self.files:
            return httpx2.Response(300, content=SEVERAL_FILES)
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
    return {
        "fmx4": f"{sequence}.02/zip",
        "xhtml": f"{sequence}.03/DOC_1",
        "xhtml-zip": f"{sequence}.03/zip",
    }[fmt]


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
    count_answer = staticmethod(count_answer)
    partial = PARTIAL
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

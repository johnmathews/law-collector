"""Fixtures for the nl_op tests: the repository and its SRU, played back from recordings.

`recorded/` holds responses recorded from the live source on 2026-12-14 with the
project's User-Agent:

- `events-2026-12-11.xml`, `events-2026-12-14.xml`: the repository's event files for those
  days, **trimmed** to the events of a few dozen publications (the full files are 2.9 and
  2.8 MB). Every kept line is byte-identical and in its original order. 2026-12-11 keeps
  the five national publications that have golden fixtures, two Staatscourant notices
  whose text was withdrawn (`stcrt-2026-29643`, `-32012`), two onopgemaakt Kamerstukken
  without XML, and 25 publications of out-of-scope collections, 19 of them decentralised
  (12 `gmb`, 3 `prb`, 3 `wsb`, 1 `bgr`). 2026-12-14 keeps the Staatscourant and
  Handelingen fixtures, a Handelingen item removed and added again
  (`h-tk-20252026-57-6`), and 5 decentralised publications;
- `sru-national-2026-12-11-p1.xml`, `sru-national-2026-12-13-p1.xml`: the first page (5
  records) of the national SRU day slice of each day, 728 and 161 records in all;
- `sru-identifier-<identifier>.xml`: SRU's answers to a query for one publication, recorded on
  2027-01-02: `stcrt-2026-46054`, and a number that no publication has;
- `metadata-<identifier>.xml`: the metadata manifestation of each golden fixture.

`OpApi` serves them through an `httpx2.MockTransport`, so no test touches the network.
It behaves like the source where the source is odd: a day without an event file is a
301 to the repository root, which answers 204. SRU pages that were not recorded are
synthesised by `sru_response`, in the recorded shape.

Postgres follows the stack convention (plan §10): the fixtures are W3's, loaded by path
through `tests/runs/conftest.py`, so each stack-backed test gets a private migrated
database, skipped when Postgres is down and failing instead under
`LAWC_REQUIRE_STACK=1`. Nothing is shared between tests (xdist-safe).
"""

import importlib.util
import re
from collections.abc import AsyncIterator, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest

from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.base import SourceHttp
from lawc.collectors.nl_op.collector import NlOpCollector
from lawc.collectors.registry import RegisteredSource, load_source_package
from lawc.fetch import Fetcher, ManualClock

TESTS = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
RECORDED = HERE / "recorded"
PACKAGE = TESTS.parent / "src" / "lawc" / "collectors" / "nl_op"
FIXTURES = PACKAGE / "fixtures"
REPO_HOST = "repository.officiele-overheidspublicaties.nl"
SRU_HOST = "repository.overheid.nl"
REPO = f"https://{REPO_HOST}/officielepublicaties"
DAY = date(2026, 12, 11)
_IDENTIFIER_IN_QUERY = re.compile(r'dt\.identifier=="([^"]+)"')
_DAY_IN_QUERY = re.compile(r"dt\.modified==(\d{4}-\d{2}-\d{2})")
_NAME_IN_QUERY = re.compile(r'w\.publicatienaam=="([^"]+)"')

# The golden fixtures: identifier -> (case, collection, group).
PUBLICATIONS: dict[str, tuple[str, str, str]] = {
    "stb-2026-454": ("stb_decree", "stb", "2026"),
    "stcrt-2026-24909-n1": ("stcrt_rectification", "stcrt", "2026"),
    "trb-2026-134": ("trb_treaty", "trb", "2026"),
    "kst-21501-02-3517": ("kst_motion", "kst", "21501-02"),
    "h-tk-20262027-13-1": ("h_tk_opening", "h-tk", "20262027"),
    "ah-tk-20262027-621": ("ah_tk_answers", "ah-tk", "20262027"),
    "kv-tk-2026Z27218": ("kv_tk_questions", "kv-tk", "2026"),
}


def _load_runs_conftest() -> ModuleType:
    path = TESTS / "runs" / "conftest.py"
    spec = importlib.util.spec_from_file_location("lawc_tests_nl_op_run_fixtures", path)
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


def fixture_raw(case: str) -> bytes:
    return (FIXTURES / f"{case}.raw.xml").read_bytes()


def xml_url(collection: str, group: str, identifier: str) -> str:
    return f"{REPO}/{collection}/{group}/{identifier}/1/xml/{identifier}.xml"


def metadata_url(collection: str, group: str, identifier: str) -> str:
    return f"{REPO}/{collection}/{group}/{identifier}/1/metadata/metadata.xml"


# --- synthesised responses (shaped like the recorded ones) --------------------------- #


def event_file(day: str, events: Iterable[tuple[str, str, str]]) -> bytes:
    """An event file: one `(itempath, time_created, action)` per event."""
    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        '<events xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
        f'xmlns:xsd="http://www.w3.org/2001/XMLSchema" dag="{day}">',
    ]
    for itempath, time_created, action in events:
        name = itempath.rsplit("/", 1)[1]
        lines.append(
            f'  <event itempath="{itempath}" itemname="{name}" '
            f'time_created="{time_created}" action="{action}" />'
        )
    lines.append("</events>")
    return "\n".join(lines).encode()


def published(collection: str, group: str, identifier: str, at: str) -> list[tuple[str, str, str]]:
    """The six `Toegevoegd` events of a new publication, all at `at` (`HH:MM:SS+01:00`)."""
    base = f"{collection}/{group}/{identifier}/1"
    return [
        (f"{base}/{m}", at, "Toegevoegd")
        for m in ("metadataowms", "pdf", "odt", "xml", "html", "metadata")
    ]


def sru_response(
    rows: Iterable[dict[str, Any]], *, total: int | None = None, next_position: int | None = None
) -> bytes:
    """An SRU 2.0 searchRetrieveResponse. Keys per row: `id`, `collection`, `group`,
    `name` (the publicatienaam) and optional `xml` (default true)."""
    items = list(rows)
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<sru:searchRetrieveResponse "
        'xmlns:overheidwetgeving="http://standaarden.overheid.nl/wetgeving/" '
        'xmlns:dcterms="http://purl.org/dc/terms/" '
        'xmlns:sru="http://docs.oasis-open.org/ns/search-ws/sruResponse" '
        'xmlns:gzd="http://standaarden.overheid.nl/sru" '
        'xmlns:c="http://standaarden.overheid.nl/collectie/">'
        "<sru:version>2.0</sru:version>",
        f"<sru:numberOfRecords>{len(items) if total is None else total}</sru:numberOfRecords>",
        "<sru:records>",
    ]
    for position, row in enumerate(items, start=1):
        base = (
            f"https://{SRU_HOST}/frbr/officielepublicaties/{row['collection']}/{row['group']}/"
            f"{row['id']}/1"
        )
        manifestations = ["metadata", "metadataowms", "pdf"]
        if row.get("xml", True):
            manifestations += ["xml"]
        main = (
            f"{base}/xml/{row['id']}.xml" if row.get("xml", True) else f"{base}/pdf/{row['id']}.pdf"
        )
        urls = "".join(
            f'<gzd:itemUrl manifestation="{m}">{base}/{m}/{row["id"]}.{m}</gzd:itemUrl>'
            for m in manifestations
        )
        parts.append(
            "<sru:record><sru:recordSchema>http://standaarden.overheid.nl/sru/</sru:recordSchema>"
            "<sru:recordPacking>xml</sru:recordPacking><sru:recordData><gzd:gzd>"
            "<gzd:originalData><overheidwetgeving:meta><overheidwetgeving:owmskern>"
            f"<dcterms:identifier>{row['id']}</dcterms:identifier>"
            "<dcterms:modified>2026-12-11</dcterms:modified>"
            "</overheidwetgeving:owmskern><overheidwetgeving:tpmeta>"
            "<c:product-area>officielepublicaties</c:product-area>"
            f"<overheidwetgeving:publicatienaam>{row['name']}</overheidwetgeving:publicatienaam>"
            "</overheidwetgeving:tpmeta></overheidwetgeving:meta></gzd:originalData>"
            f"<gzd:enrichedData><gzd:url>{main}</gzd:url>{urls}"
            "<gzd:timestamp>2026-12-11T09:32:11.642006+01:00</gzd:timestamp>"
            "</gzd:enrichedData></gzd:gzd></sru:recordData>"
            f"<sru:recordPosition>{position}</sru:recordPosition></sru:record>"
        )
    parts.append("</sru:records>")
    if next_position is not None:
        parts.append(f"<sru:nextRecordPosition>{next_position}</sru:nextRecordPosition>")
    parts.append("</sru:searchRetrieveResponse>")
    return "".join(parts).encode()


EMPTY_SRU = sru_response([])


# --- the mock source ----------------------------------------------------------------- #


@dataclass
class OpApi:
    """The repository and its SRU, scripted. Unknown paths answer 404.

    `file_status` makes a publication's XML answer that status instead (410, 503, ...);
    `file_redirects` makes it answer 301 to that path on the repository host, or to that URL
    (`/` is the host root, which answers 204: how the repository answers a removed file,
    W45; the SRU host's root answers 204 too, and its paths other than the SRU endpoint
    404), and `empty_paths` are other paths that answer 204. `root_status` and `root_error`
    change what the repository host's root answers; `file_errors` makes a request for a
    publication's XML raise that transport error (a refused connection, a timeout).
    `sru` maps `(day, name or None, startRecord)` to a body: `name` is the single
    publicatienaam of a per-collection query, None for the query over all seven.
    `by_identifier` maps an identifier to the answer to a query for that one publication.
    Unscripted SRU queries answer an empty result.
    """

    events: dict[str, bytes] = field(default_factory=dict)
    event_status: dict[str, int] = field(default_factory=dict)
    sru: dict[tuple[str, str | None, int], bytes] = field(default_factory=dict)
    by_identifier: dict[str, bytes] = field(default_factory=dict)
    sru_status: int = 200
    files: dict[str, bytes] = field(default_factory=dict)
    file_status: dict[str, int] = field(default_factory=dict)
    file_redirects: dict[str, str] = field(default_factory=dict)
    empty_paths: set[str] = field(default_factory=set)
    root_status: int = 204
    root_error: httpx2.TransportError | None = None
    file_errors: dict[str, httpx2.TransportError] = field(default_factory=dict)
    metadata: dict[str, bytes] = field(default_factory=dict)
    etags: dict[str, str] = field(default_factory=dict)
    requests: list[httpx2.Request] = field(default_factory=list)

    def paths(self, host: str) -> list[str]:
        return [r.url.path for r in self.requests if r.url.host == host]

    def sru_queries(self) -> list[tuple[str, str | None, int, int]]:
        """Each SRU request as (day, single name or None, startRecord, maximumRecords)."""
        out = []
        for request in self.requests:
            if request.url.host == SRU_HOST:
                out.append((*_sru_key(request), int(_params(request)["maximumRecords"][0])))
        return out

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if request.url.host == SRU_HOST:
            if request.url.path == "/":
                return httpx2.Response(204)
            if request.url.path != "/sru":
                return httpx2.Response(404)
            return self._sru(request)
        path = request.url.path
        if path == "/":
            if self.root_error is not None:
                raise self.root_error
            return httpx2.Response(self.root_status)
        if path in self.empty_paths:
            return httpx2.Response(204)
        if path.startswith("/officielepublicaties/_events/"):
            day = path.removeprefix("/officielepublicaties/_events/").removesuffix(".xml")
            if day in self.event_status:
                return httpx2.Response(self.event_status[day], text="kapot")
            if day not in self.events:
                return httpx2.Response(301, headers={"Location": f"https://{REPO_HOST}/"})
            return httpx2.Response(200, content=self.events[day])
        parts = path.strip("/").split("/")
        # officielepublicaties/<collection>/<group>/<id>/<version>/<manifestation>/<file>
        if len(parts) == 7 and parts[5] in ("xml", "metadata"):
            identifier, kind = parts[3], parts[5]
            if kind == "xml" and identifier in self.file_errors:
                raise self.file_errors[identifier]
            if kind == "xml" and identifier in self.file_redirects:
                target = self.file_redirects[identifier]
                location = target if "://" in target else f"https://{REPO_HOST}{target}"
                return httpx2.Response(301, headers={"Location": location})
            if kind == "xml" and identifier in self.file_status:
                return httpx2.Response(self.file_status[identifier], text="nee")
            store = self.files if kind == "xml" else self.metadata
            body = store.get(identifier)
            if body is None:
                return httpx2.Response(404)
            etag = self.etags.get(f"{kind}:{identifier}")
            if etag is not None and request.headers.get("if-none-match") == etag:
                return httpx2.Response(304, headers={"ETag": etag})
            headers = {"Content-Type": "application/xml"}
            if etag is not None:
                headers["ETag"] = etag
            return httpx2.Response(200, content=body, headers=headers)
        return httpx2.Response(404)

    def _sru(self, request: httpx2.Request) -> httpx2.Response:
        if request.headers.get("accept") != "application/xml":
            return httpx2.Response(406, content=EMPTY_SRU)
        if self.sru_status != 200:
            return httpx2.Response(self.sru_status, text="storing")
        params = _params(request)
        assert params["operation"] == ["searchRetrieve"]
        assert params["version"] == ["2.0"]
        assert "c.product-area==officielepublicaties" in params["query"][0]
        if (named := _IDENTIFIER_IN_QUERY.search(params["query"][0])) is not None:
            return httpx2.Response(200, content=self.by_identifier.get(named.group(1), EMPTY_SRU))
        return httpx2.Response(200, content=self.sru.get(_sru_key(request), EMPTY_SRU))

    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self.handle)

    def serve(self, identifier: str) -> None:
        """Serve a golden fixture's XML and recorded metadata under its identifier."""
        case = PUBLICATIONS[identifier][0]
        self.files[identifier] = fixture_raw(case)
        self.metadata[identifier] = recorded(f"metadata-{identifier}.xml")


def _params(request: httpx2.Request) -> dict[str, list[str]]:
    return parse_qs(urlsplit(str(request.url)).query)


def _sru_key(request: httpx2.Request) -> tuple[str, str | None, int]:
    query = _params(request)["query"][0]
    day_match = _DAY_IN_QUERY.search(query)
    assert day_match is not None, query
    names = _NAME_IN_QUERY.findall(query)
    single = names[0] if len(names) == 1 else None
    return (day_match.group(1), single, int(_params(request)["startRecord"][0]))


def recorded_day_api() -> OpApi:
    """The source as recorded on 2026-12-11: its (trimmed) event file, the first page of
    its SRU slice, and the golden fixtures' files."""
    api = OpApi(
        events={"2026-12-11": recorded("events-2026-12-11.xml")},
        sru={("2026-12-11", None, 1): recorded("sru-national-2026-12-11-p1.xml")},
    )
    for identifier in PUBLICATIONS:
        api.serve(identifier)
    return api


@pytest.fixture
def nl_op() -> RegisteredSource:
    return load_source_package(PACKAGE)


@pytest.fixture
def day_api() -> OpApi:
    return recorded_day_api()


@pytest.fixture
def pin_today(monkeypatch: pytest.MonkeyPatch) -> Callable[[date], None]:
    """Fix the collector's idea of today (Amsterdam), which bounds the days it reads."""

    def pin(day: date) -> None:
        monkeypatch.setattr(NlOpCollector, "today", lambda self: day)

    pin(DAY)
    return pin


MakeCollector = Callable[[OpApi], Any]


@pytest.fixture
def online(nl_op: RegisteredSource) -> MakeCollector:
    """`async with online(api) as collector`: a collector whose HTTP is the mock `api`."""

    @asynccontextmanager
    async def make(api: OpApi) -> AsyncIterator[NlOpCollector]:
        store = InMemoryBlobStore()
        async with Fetcher(
            nl_op.config.host_policies(), store, transport=api.transport(), clock=ManualClock()
        ) as fetcher:
            collector = nl_op.create(SourceHttp(fetcher, store))
            assert isinstance(collector, NlOpCollector)
            yield collector

    return make


class Kit:
    """The helpers above, for test modules (they reach them through the `kit` fixture)."""

    recorded = staticmethod(recorded)
    fixture_raw = staticmethod(fixture_raw)
    xml_url = staticmethod(xml_url)
    metadata_url = staticmethod(metadata_url)
    event_file = staticmethod(event_file)
    published = staticmethod(published)
    sru_response = staticmethod(sru_response)
    recorded_day_api = staticmethod(recorded_day_api)
    publications = PUBLICATIONS
    Api = OpApi


@pytest.fixture
def kit() -> type[Kit]:
    return Kit

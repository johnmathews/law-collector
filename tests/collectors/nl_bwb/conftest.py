"""Fixtures for the nl_bwb tests: the BWB's two hosts, played back from recorded responses.

`recorded/` holds responses recorded from the live source on 2026-12-14 with the
project's User-Agent, byte for byte:

- `events-2026-12-11.xml`: the repository's event file for 2026-12-11;
- `sru-modified-2026-12-11.xml`: SRU's answer to `dcterms.modified=2026-12-11` (65
  records). The tests serve it for `dcterms.modified>=2026-12-11`, which is what
  discovery asks on that day;
- `manifest-<BWB-id>.xml`: five manifests;
- `manifest-BWBR0001823.xml` and `BWBR0001823_1997-01-01_0.xml`, recorded on 2026-12-18:
  a stale manifest entry, whose declared size and SHA-512 are those of a file the
  repository re-rendered in 2017 (W34, `test_stale_manifest.py`).

`BwbApi` serves them through an `httpx2.MockTransport`, so no test touches the network.
It behaves like the source where the source is odd: SRU answers 406 to a request without
`Accept: application/xml` (F13), and a day without an event file is a 301 to the
repository root, which answers 204. Regulations with no recorded manifest get one
synthesised from their SRU records (`synthetic_manifest`), marked by a fake hash.

Postgres follows the stack convention (plan §10): the fixtures are W3's, loaded by path
through `tests/runs/conftest.py`, so each stack-backed test gets a private migrated
database, skipped when Postgres is down and failing instead under
`LAWC_REQUIRE_STACK=1`. Nothing is shared between tests (xdist-safe).
"""

import hashlib
import importlib.util
import xml.etree.ElementTree as ET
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
from lawc.collectors.nl_bwb.collector import NlBwbCollector
from lawc.collectors.registry import RegisteredSource, load_source_package
from lawc.fetch import Fetcher, ManualClock

TESTS = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
RECORDED = HERE / "recorded"
PACKAGE = TESTS.parent / "src" / "lawc" / "collectors" / "nl_bwb"
FIXTURES = PACKAGE / "fixtures"
REPO_HOST = "repository.officiele-overheidspublicaties.nl"
SRU_HOST = "zoekservice.overheid.nl"
REPO = f"https://{REPO_HOST}/bwb"
DAY = date(2026, 12, 11)
SRU_NS = {
    "srw": "http://www.loc.gov/zing/srw/",
    "dcterms": "http://purl.org/dc/terms/",
    "bwb": "http://standaarden.overheid.nl/bwb/terms/",
}


def _load_runs_conftest() -> ModuleType:
    path = TESTS / "runs" / "conftest.py"
    spec = importlib.util.spec_from_file_location("lawc_tests_nl_bwb_run_fixtures", path)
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


def file_url(bwb_id: str, label: str) -> str:
    return f"{REPO}/{bwb_id}/{label}/xml/{bwb_id}_{label}.xml"


# --- synthesised responses (shaped like the recorded ones) --------------------------- #


def sru_response(
    records: Iterable[dict[str, str]], *, total: int | None = None, next_position: int | None = None
) -> bytes:
    """An SRU searchRetrieveResponse with one BWB record per dict.

    Keys: `id`, `label`, `start`, `end` (the inclusive einddatum, `9999-12-31` if open).
    """
    rows = list(records)
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<searchRetrieveResponse xmlns="http://www.loc.gov/zing/srw/">',
        "<version>1.2</version>",
        f"<numberOfRecords>{len(rows) if total is None else total}</numberOfRecords>",
        "<records>",
    ]
    for position, row in enumerate(rows, start=1):
        bwb_id, label = row["id"], row["label"]
        parts.append(
            "<record><recordSchema>http://standaarden.overheid.nl/sru/</recordSchema>"
            "<recordPacking>xml</recordPacking><recordData>"
            '<gzd xmlns="http://standaarden.overheid.nl/sru" '
            'xmlns:dcterms="http://purl.org/dc/terms/" '
            'xmlns:overheidbwb="http://standaarden.overheid.nl/bwb/terms/">'
            "<originalData><overheidbwb:meta><owmskern>"
            f"<dcterms:identifier>{bwb_id}</dcterms:identifier>"
            "<dcterms:modified>2026-12-11</dcterms:modified>"
            "</owmskern><bwbipm>"
            f"<overheidbwb:geldigheidsperiode_startdatum>{row['start']}"
            "</overheidbwb:geldigheidsperiode_startdatum>"
            f"<overheidbwb:geldigheidsperiode_einddatum>{row['end']}"
            "</overheidbwb:geldigheidsperiode_einddatum>"
            "</bwbipm></overheidbwb:meta></originalData><enrichedData>"
            f"<overheidbwb:locatie_toestand>{file_url(bwb_id, label)}"
            "</overheidbwb:locatie_toestand>"
            f"<overheidbwb:locatie_manifest>{REPO}/{bwb_id}/manifest.xml"
            "</overheidbwb:locatie_manifest>"
            "</enrichedData></gzd></recordData>"
            f"<recordPosition>{position}</recordPosition></record>"
        )
    parts.append("</records>")
    if next_position is not None:
        parts.append(f"<nextRecordPosition>{next_position}</nextRecordPosition>")
    parts.append("</searchRetrieveResponse>")
    return "".join(parts).encode()


def manifest_xml(bwb_id: str, expressions: Iterable[dict[str, Any]]) -> bytes:
    """A manifest in the repository's shape. Keys per expression: `label`, `start`,
    `end`, optional `modified`, `sha512`, `size`, `deleted`. Without `size` the entry
    declares none, so a hash mismatch fails the fetch as it always did (W34)."""
    parts = [f'<?xml version="1.0" encoding="utf-8"?><work label="{bwb_id}">']
    for row in expressions:
        label = row["label"]
        sha512 = row.get("sha512") or hashlib.sha512(f"synthetic {label}".encode()).hexdigest()
        deleted = "true" if row.get("deleted") else "false"
        size = f"<size>{row['size']}</size>" if "size" in row else ""
        parts.append(
            f'<expression label="{label}"><metadata>'
            f"<datum_inwerkingtreding>{row['start']}</datum_inwerkingtreding>"
            f"<einddatum>{row['end']}</einddatum>"
            f"<zichtdatum_start>{row['start']}</zichtdatum_start>"
            "<zichtdatum_eind>9999-12-31</zichtdatum_eind>"
            f"<tijdstip_laatste_wijziging>{row.get('modified', '2026-12-11T17:43:00+01:00')}"
            "</tijdstip_laatste_wijziging></metadata>"
            '<manifestation label="xml"><metadata>'
            f"<hashcode>{sha512}</hashcode>{size}</metadata>"
            f'<item label="{bwb_id}_{label}.xml" _deleted="{deleted}" /></manifestation>'
            "</expression>"
        )
    parts.append("</work>")
    return "".join(parts).encode()


def sru_rows(body: bytes) -> list[dict[str, str]]:
    """The records of a recorded SRU page, as `sru_response` rows."""
    root = ET.fromstring(body)  # noqa: S314 - a recorded file from this repository
    rows = []
    for record in root.iterfind(".//srw:record", SRU_NS):
        url = record.findtext(".//bwb:locatie_toestand", "", SRU_NS)
        rows.append(
            {
                "id": record.findtext(".//dcterms:identifier", "", SRU_NS),
                "label": url.rsplit("/", 3)[1],
                "start": record.findtext(".//bwb:geldigheidsperiode_startdatum", "", SRU_NS),
                "end": record.findtext(".//bwb:geldigheidsperiode_einddatum", "", SRU_NS),
            }
        )
    return rows


def synthetic_manifest(bwb_id: str, rows: Iterable[dict[str, str]]) -> bytes:
    return manifest_xml(bwb_id, [row for row in rows if row["id"] == bwb_id])


# --- the mock source ----------------------------------------------------------------- #


@dataclass
class BwbApi:
    """The repository and SRU, scripted. Unknown paths answer 404."""

    events: dict[str, bytes] = field(default_factory=dict)
    event_status: dict[str, int] = field(default_factory=dict)
    sru: dict[tuple[str, int], bytes] = field(default_factory=dict)
    sru_status: int = 200
    manifests: dict[str, bytes] = field(default_factory=dict)
    manifest_status: dict[str, int] = field(default_factory=dict)
    files: dict[str, bytes] = field(default_factory=dict)
    etags: dict[str, str] = field(default_factory=dict)
    last_modified: dict[str, str] = field(default_factory=dict)
    requests: list[httpx2.Request] = field(default_factory=list)

    def paths(self, host: str) -> list[str]:
        return [r.url.path for r in self.requests if r.url.host == host]

    def sru_queries(self) -> list[tuple[str, int]]:
        out = []
        for request in self.requests:
            if request.url.host == SRU_HOST:
                params = parse_qs(urlsplit(str(request.url)).query)
                out.append((params["query"][0], int(params["startRecord"][0])))
        return out

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if request.url.host == SRU_HOST:
            return self._sru(request)
        path = request.url.path
        if path == "/":
            return httpx2.Response(204)
        if path.startswith("/bwb/_events/"):
            day = path.removeprefix("/bwb/_events/").removesuffix(".xml")
            if day in self.event_status:
                return httpx2.Response(self.event_status[day], text="kapot")
            if day not in self.events:
                return httpx2.Response(301, headers={"Location": f"https://{REPO_HOST}/"})
            return httpx2.Response(200, content=self.events[day])
        parts = path.strip("/").split("/")
        if len(parts) == 3 and parts[2] == "manifest.xml":
            if parts[1] in self.manifest_status:
                return httpx2.Response(self.manifest_status[parts[1]], text="nee")
            body = self.manifests.get(parts[1])
            return httpx2.Response(404) if body is None else httpx2.Response(200, content=body)
        if len(parts) == 5 and parts[3] == "xml":
            key = f"{parts[1]}/{parts[2]}"
            body = self.files.get(key)
            if body is None:
                return httpx2.Response(404)
            etag = self.etags.get(key)
            if etag is not None and request.headers.get("if-none-match") == etag:
                return httpx2.Response(304, headers={"ETag": etag})
            headers = {"Content-Type": "application/xml"}
            if etag is not None:
                headers["ETag"] = etag
            if key in self.last_modified:
                headers["Last-Modified"] = self.last_modified[key]
            return httpx2.Response(200, content=body, headers=headers)
        return httpx2.Response(404)

    def _sru(self, request: httpx2.Request) -> httpx2.Response:
        if request.headers.get("accept") != "application/xml":
            return httpx2.Response(406, content=sru_response([]))  # F13: a valid body, but 406
        if self.sru_status != 200:
            return httpx2.Response(self.sru_status, text="storing")
        params = parse_qs(urlsplit(str(request.url)).query)
        assert params["x-connection"] == ["BWB"]
        key = (params["query"][0], int(params["startRecord"][0]))
        return httpx2.Response(200, content=self.sru.get(key, sru_response([])))

    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self.handle)


def recorded_day_api() -> BwbApi:
    """The source as it stood on the evening of 2026-12-11, from the recordings."""
    sru_page = recorded("sru-modified-2026-12-11.xml")
    rows = sru_rows(sru_page)
    api = BwbApi(
        events={"2026-12-11": recorded("events-2026-12-11.xml")},
        sru={("dcterms.modified>=2026-12-11", 1): sru_page},
    )
    for bwb_id in sorted({row["id"] for row in rows}):
        path = RECORDED / f"manifest-{bwb_id}.xml"
        api.manifests[bwb_id] = (
            path.read_bytes() if path.exists() else synthetic_manifest(bwb_id, rows)
        )
    return api


@pytest.fixture
def nl_bwb() -> RegisteredSource:
    return load_source_package(PACKAGE)


@pytest.fixture
def day_api() -> BwbApi:
    return recorded_day_api()


@pytest.fixture
def pin_today(monkeypatch: pytest.MonkeyPatch) -> Callable[[date], None]:
    """Fix the collector's idea of today (Amsterdam), which bounds the event-file days."""

    def pin(day: date) -> None:
        monkeypatch.setattr(NlBwbCollector, "today", lambda self: day)

    pin(DAY)
    return pin


MakeCollector = Callable[[BwbApi], Any]


@pytest.fixture
def online(nl_bwb: RegisteredSource) -> MakeCollector:
    """`async with online(api) as collector`: a collector whose HTTP is the mock `api`."""

    @asynccontextmanager
    async def make(api: BwbApi) -> AsyncIterator[NlBwbCollector]:
        store = InMemoryBlobStore()
        async with Fetcher(
            nl_bwb.config.host_policies(), store, transport=api.transport(), clock=ManualClock()
        ) as fetcher:
            collector = nl_bwb.create(SourceHttp(fetcher, store))
            assert isinstance(collector, NlBwbCollector)
            yield collector

    return make


class Kit:
    """The helpers above, for test modules (they reach them through the `kit` fixture)."""

    recorded = staticmethod(recorded)
    fixture_raw = staticmethod(fixture_raw)
    file_url = staticmethod(file_url)
    manifest_xml = staticmethod(manifest_xml)
    sru_response = staticmethod(sru_response)
    sru_rows = staticmethod(sru_rows)
    recorded_day_api = staticmethod(recorded_day_api)
    Api = BwbApi


@pytest.fixture
def kit() -> type[Kit]:
    return Kit

"""The template every new source starts from works end to end: discover, fetch, parse.

The contract suite parses its fixtures; this drives its discovery and fetching through
the real fetch layer against a mocked API, so a scaffolded source starts from code that
runs, not only from code that imports.
"""

import json
from datetime import UTC, datetime

import httpx2

from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.base import DocRefKind, SourceHttp
from lawc.collectors.registry import load_source_package
from lawc.collectors.scaffold import TEMPLATE_DIR
from lawc.fetch import Fetcher

DOCUMENT = {
    "schema": "template-1",
    "id": "D1",
    "version": "D1@2026-01-01",
    "language": "nl",
    "title": "Wet D1",
    "valid_from": "2026-01-01",
    "articles": [{"number": "1", "heading": None, "text": "Tekst."}],
}


def _api(request: httpx2.Request) -> httpx2.Response:
    if request.url.path == "/changes":
        assert request.url.params["since"] == "2026-12-01T00:00:00+00:00"
        items = [
            {"id": "D1", "action": "added", "url": "https://api.example.invalid/docs/D1.json"},
            {"id": "D0", "action": "withdrawn"},
        ]
        return httpx2.Response(200, json={"items": items})
    return httpx2.Response(200, content=json.dumps(DOCUMENT).encode())


async def test_the_template_discovers_fetches_and_parses() -> None:
    source = load_source_package(TEMPLATE_DIR, check_key=False)
    store = InMemoryBlobStore()
    transport = httpx2.MockTransport(_api)
    async with Fetcher(source.config.host_policies(), store, transport=transport) as fetcher:
        collector = source.create(SourceHttp(fetcher, store))
        refs = [ref async for ref in collector.discover(datetime(2026, 12, 1, tzinfo=UTC))]
        assert [(ref.native_id, ref.kind) for ref in refs] == [
            ("D1", DocRefKind.DOCUMENT),
            ("D0", DocRefKind.WITHDRAWN),
        ]
        raw = await collector.fetch(refs[0])

    assert collector.declared_schema_version(raw) == "template-1"
    document = collector.parse(raw)
    assert document.work.native_id == "D1"
    assert [p.text for p in document.provisions] == ["Tekst."]
    assert document.expression.raw_sha256 == raw.sha256

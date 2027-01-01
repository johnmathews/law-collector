"""A made-up FCA API in the shape of the real one (docs/sources/uk-fca-handbook.md §3).

No text and no key here is real. The database fixtures are those of `tests/runs`, loaded by path as
the other sources' tests do.
"""

import importlib.util
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

import lawc.collectors.uk_fca_handbook
from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.registry import RegisteredSource, load_source_package
from lawc.collectors.uk_fca_handbook import collector
from lawc.config import PORTAL_KEYS, Settings
from lawc.db.session import create_session_factory
from lawc.fetch import ManualClock
from lawc.runs.service import RunEnvironment

TESTS = Path(__file__).resolve().parents[2]
SETTING = "uk_fca_handbook_api_key"
KEY = "MADE-UP-KEY.0123456789"
KEY_HOSTS = PORTAL_KEYS[SETTING]
"""As `lawc.config` has it: read at import, before a test's own list takes its place."""


def _load_runs_conftest() -> ModuleType:
    path = TESTS / "runs" / "conftest.py"
    spec = importlib.util.spec_from_file_location("lawc_tests_uk_fca_run_fixtures", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_runs = _load_runs_conftest()
postgres_available = _runs.postgres_available
template_database = _runs.template_database
fresh_database_url = _runs.fresh_database_url
restored_logging = _runs.restored_logging

Node = dict[str, Any]


def node(kind: str, entity_id: str | None, *parts: Node, deleted: bool | None = None) -> Node:
    """One node of either tree."""
    return {
        "id": 1,  # a number that the real trees repeat: nothing may depend on it
        "name": f"{entity_id} A made-up {kind}",
        "type": kind,
        "lastmodifieddate": "2026-06-26",
        "entityId": entity_id,
        "isDeleted": deleted,
        "parts": list(parts),
    }


@dataclass
class FcaApi:
    """The five routes. `chapters` and `standards` are what the two trees name."""

    day: str = "2027-01-01"
    chapters: list[Node] = field(
        default_factory=lambda: [
            node("chapter", "prin1", node("section", "prin1s1")),
            node("chapter", "prin2a"),
        ]
    )
    standards: list[Node] = field(
        default_factory=lambda: [
            node("chapter", "s1c1"),
            node("chapter", "s1c2", node("section", "s1c2s3", node("subsection", "s1c2s3ss4"))),
        ]
    )
    answers: dict[str, httpx2.Response] = field(default_factory=dict)
    """What a route, or a chapter's id, answers in place of the usual."""
    asked: list[tuple[str, Any]] = field(default_factory=list)
    keys: set[str | None] = field(default_factory=set)

    def tree(self) -> dict[str, Any]:
        return {
            "generated_at": self.day,
            "tree": [node("blocks", "hls", node("sourcebook", "prin", *self.chapters))],
        }

    def standards_tree(self) -> dict[str, Any]:
        gone = node("sourcebook", "s9", deleted=True)
        book = node("sourcebook", "s1", *self.standards, deleted=False)
        return {"technical_standards": [node("blocks", "b1", book, gone)]}

    async def handle(self, request: httpx2.Request) -> httpx2.Response:
        route, body = request.url.path.removeprefix("/"), json.loads(request.content)
        assert (request.method, request.url.host) == ("POST", "api.handbook.fca.org.uk")
        self.asked.append((route, body))
        self.keys.add(request.headers.get("Authorization"))
        instead = self.answers.get(body.get("chapter_id", route))
        if instead is not None:
            return httpx2.Response(instead.status_code, content=instead.content)
        if route == "get_all_handbook_tree":
            return httpx2.Response(200, json=self.tree())
        if route == "get_all_technical_standard_tree":
            return httpx2.Response(200, json=self.standards_tree())
        if route == "get_latest_glossary":
            term = {"Id": 1, "TermId": "G1", "Term": "a term", "GlossaryHtml": "<p>Made up.</p>"}
            return httpx2.Response(200, json={"glossary": [term]})
        rule = {"Id": 1, "ProvisionId": f"{body['chapter_id']}p1", "Content": "<p>Made up.</p>"}
        return httpx2.Response(200, json={"provision": [rule]})

    def asked_for(self) -> list[str]:
        """Each question by its chapter, or else by its route, in the order in which it came."""
        return [body.get("chapter_id", route) for route, body in self.asked]


@pytest.fixture
def fca() -> RegisteredSource:
    return load_source_package(Path(lawc.collectors.uk_fca_handbook.__file__).parent)


@pytest.fixture
def api() -> FcaApi:
    return FcaApi()


@pytest.fixture
async def env(
    fresh_database_url: str, api: FcaApi, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[RunEnvironment]:
    monkeypatch.setitem(PORTAL_KEYS, SETTING, KEY_HOSTS)
    # The made-up trees name two chapters each.
    small = tuple(replace(tree, fewest=2) for tree in collector.TREES)
    monkeypatch.setattr(collector, "TREES", small)
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    try:
        yield RunEnvironment(
            engine=engine,
            session_factory=create_session_factory(engine),
            blobstore=InMemoryBlobStore(),
            transport=httpx2.MockTransport(api.handle),
            clock=ManualClock(),
            settings=Settings(_env_file=None, uk_fca_handbook_api_key=SecretStr(KEY)),
        )
    finally:
        await engine.dispose()

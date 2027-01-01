"""The source `uk_govuk` beside a made-up portal (`govuk_portal.py`).

The database fixtures are those of `tests/runs`, loaded by path as the other sources' tests do.
"""

import importlib.util
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING

import httpx2
import pytest
from sqlalchemy.ext.asyncio import create_async_engine

import lawc.collectors.uk_govuk
from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.registry import RegisteredSource, load_source_package
from lawc.collectors.uk_govuk import collector
from lawc.db.session import create_session_factory
from lawc.fetch import ManualClock
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.collectors.uk_govuk.govuk_portal import (
        FEWEST,
        GUIDANCE,
        MANUAL,
        NOW,
        OLD,
        PAGE,
        SECTIONS,
        GovUk,
        html,
        pdf,
    )
else:  # pytest puts this folder on the path, not the repository
    from govuk_portal import FEWEST, GUIDANCE, MANUAL, NOW, OLD, PAGE, SECTIONS, GovUk, html, pdf

TESTS = Path(__file__).resolve().parents[2]


def _load_runs_conftest() -> ModuleType:
    path = TESTS / "runs" / "conftest.py"
    spec = importlib.util.spec_from_file_location("lawc_tests_uk_govuk_run_fixtures", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_runs = _load_runs_conftest()
postgres_available = _runs.postgres_available
template_database = _runs.template_database
fresh_database_url = _runs.fresh_database_url
restored_logging = _runs.restored_logging


@pytest.fixture
def govuk() -> RegisteredSource:
    """The source as it is, but for the numbers that its list has to reach, and without files:
    what it does for documents and their pages is the same with and without them."""
    source = load_source_package(Path(lawc.collectors.uk_govuk.__file__).parent)
    update = {"document_types": FEWEST, "files_of": ()}
    return replace(source, config=source.config.model_copy(update=update))


@pytest.fixture
def filing(govuk: RegisteredSource) -> RegisteredSource:
    """The source with its files."""
    update = {"files_of": ("statutory_guidance", "regulation")}
    return replace(govuk, config=govuk.config.model_copy(update=update))


@pytest.fixture
def api() -> GovUk:
    made = GovUk()
    made.add(MANUAL, "hmrc_manual", updated=NOW - timedelta(hours=1))
    for path in SECTIONS:
        made.add(path)
    made.add(GUIDANCE, "statutory_guidance", attachments=[html(PAGE), pdf("towing.pdf")])
    made.add(PAGE, "html_publication", listed=False)
    made.add(OLD, "statutory_guidance", withdrawn=True)
    return made


@pytest.fixture
async def env(
    fresh_database_url: str, api: GovUk, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[RunEnvironment]:
    monkeypatch.setattr(collector, "PAGE_SIZES", (6, 5, 4))
    monkeypatch.setattr(collector, "OVERLAP", 2)
    engine = create_async_engine(fresh_database_url)
    try:
        yield RunEnvironment(
            engine=engine,
            session_factory=create_session_factory(engine),
            blobstore=InMemoryBlobStore(),
            transport=httpx2.MockTransport(api.handle),
            clock=ManualClock(),
        )
    finally:
        await engine.dispose()

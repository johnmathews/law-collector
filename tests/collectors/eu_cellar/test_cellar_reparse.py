"""`lawc reparse` on eu_cellar (W38): failures paired with their stored ZIPs by the OJ key.

End to end on a private Postgres database. Run N is a `sparql` backfill of 2026-12-11
through the mock CELLAR whose parser fails (patched, as a parser bug would) on the
recorded OJ C notice `C/2026/6591` in English and Dutch. Its stats then lose the raw
hashes, as run 7's did beyond its first 50 failures, so the re-parse must pair each
reference with its stored ZIP by the key both carry. The re-parse's network fails on any
call, and its pacing runs on a virtual clock even though the run's own clock is real.
"""

import io
import json
import zipfile
from collections.abc import AsyncIterator, Callable
from datetime import date
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from sqlalchemy import insert, select, update
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.base import ParseError, RawSnapshot
from lawc.collectors.eu_cellar.collector import EuCellarCollector
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Expression, FetchState, Run, RunKind, RunVerdict
from lawc.db.models import RawSnapshot as RawSnapshotRow
from lawc.db.session import create_session_factory
from lawc.fetch import ManualClock
from lawc.pipeline import DefaultVerdictProvider, run_pipeline
from lawc.runs import reparse
from lawc.runs.reparse import reparse_run
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.collectors.eu_cellar.conftest import CellarApi, Kit

NOTICE = "642e787c-f503-11f1-a9c0-01aa75ed71a1"  # C/2026/6591
DAY = date(2026, 12, 11)


class NoNetwork(httpx2.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        msg = f"a re-parse sent a request: {request.method} {request.url}"
        raise AssertionError(msg)


def _metadata(kit: "type[Kit]") -> dict[str, list[str]]:
    meta = json.loads((kit.fixtures / "oj_c_notice_en.meta.json").read_bytes())
    metadata: dict[str, list[str]] = meta["ref"]["hints"]["metadata"]
    return {**metadata, "format": ["ENG|fmx4", "NLD|fmx4"]}


def _rows(kit: "type[Kit]") -> list[dict[str, Any]]:
    work = {"type": "uri", "value": f"{kit.cellar}{NOTICE}"}
    return [
        {"work": work, "k": {"type": "literal", "value": key}, "v": {"type": "literal", "value": v}}
        for key, values in _metadata(kit).items()
        for v in values
    ]


def _zip(kit: "type[Kit]", language: str) -> bytes:
    return (kit.fixtures / f"oj_c_notice_{language}.raw.zip").read_bytes()


@pytest.fixture
def api(kit: "type[Kit]") -> "CellarApi":
    return kit.Api(
        rows=_rows(kit),
        sweeps={("2026-12-11T00:00:00+00:00", kit.first): kit.sweep_rows([NOTICE])},
        files={
            (NOTICE, "ENG", "fmx4"): _zip(kit, "en"),
            (NOTICE, "NLD", "fmx4"): _zip(kit, "nl"),
        },
    )


@pytest.fixture
async def env(fresh_database_url: str, api: "CellarApi") -> AsyncIterator[RunEnvironment]:
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    try:
        yield RunEnvironment(
            engine=engine,
            session_factory=create_session_factory(engine),
            blobstore=InMemoryBlobStore(),
            transport=api.transport(),
            clock=ManualClock(),
        )
    finally:
        await engine.dispose()


@pytest.fixture
def clocks(monkeypatch: pytest.MonkeyPatch) -> list[ManualClock]:
    """Every virtual clock a re-parse makes."""
    made: list[ManualClock] = []

    class Recorded(ManualClock):
        def __init__(self) -> None:
            super().__init__()
            made.append(self)

    monkeypatch.setattr(reparse, "ManualClock", Recorded)
    return made


async def _past_run(
    env: RunEnvironment, eu_cellar: RegisteredSource, monkeypatch: pytest.MonkeyPatch
) -> int:
    """Run N: both languages fail to parse; their raw hashes are then lost from its stats."""
    real = EuCellarCollector.parse

    def broken(self: EuCellarCollector, raw: RawSnapshot) -> Any:
        msg = "a parser bug"
        raise ParseError(msg)

    monkeypatch.setattr(EuCellarCollector, "parse", broken)
    outcome = await run_pipeline(
        env,
        eu_cellar,
        kind=RunKind.BACKFILL,
        window=(DAY, DAY),
        route="sparql",
        verdicts=DefaultVerdictProvider(),
    )
    monkeypatch.setattr(EuCellarCollector, "parse", real)  # the parser is fixed
    run_id = outcome.run.run_id
    async with env.session_factory() as session:
        run = await session.get(Run, run_id)
    assert run is not None
    documents = [{**item, "raw_sha256": None} for item in run.stats["failed_documents"]]
    async with env.session_factory.begin() as session:
        await session.execute(
            update(Run)
            .where(Run.id == run_id)
            .values(stats={**run.stats, "failed_documents": documents, "failed_snapshots": []})
        )
    return run_id


async def _stats(env: RunEnvironment, run_id: int) -> dict[str, Any]:
    async with env.session_factory() as session:
        run = await session.get(Run, run_id)
    assert run is not None
    return run.stats


async def _fetch_state(env: RunEnvironment) -> list[tuple[Any, ...]]:
    async with env.session_factory() as session:
        rows = await session.execute(select(FetchState).order_by(FetchState.url))
        return [(s.url, s.raw_sha256, s.last_outcome, s.last_fetched_at) for (s,) in rows]


async def test_failures_pair_with_their_zips_by_the_oj_key_and_publish(
    env: RunEnvironment,
    eu_cellar: RegisteredSource,
    monkeypatch: pytest.MonkeyPatch,
    pin_now: Callable[..., None],
    clocks: list[ManualClock],
) -> None:
    past = await _past_run(env, eu_cellar, monkeypatch)
    assert (await _stats(env, past))["failures"] == {"parse": 2}
    state = await _fetch_state(env)
    env.transport, env.clock = NoNetwork(), None  # a real clock: the re-parse brings its own

    outcome = await reparse_run(env, eu_cellar, past)

    run = outcome.run
    assert (run.discovered, run.fetched, run.parsed, run.failed) == (2, 2, 2, 0), run.error
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason
    stats = await _stats(env, run.run_id)
    assert stats["reparse"]["by_key"] == 2
    assert stats["reparse"]["by_recorded_hash"] == 0
    assert stats["reparse"]["candidates"] == 2
    assert stats["reparse"]["discovery_served"] == 2  # the sweep page and the metadata
    async with env.session_factory() as session:
        expressions = (
            await session.scalars(select(Expression).order_by(Expression.language))
        ).all()
    assert [(e.native_id, e.gazette_ref, e.run_id) for e in expressions] == [
        (f"{NOTICE}.en", "C/2026/6591", run.run_id),
        (f"{NOTICE}.nl", "C/2026/6591", run.run_id),
    ]
    assert all(e.source_metadata.get("format") == "fmx4" for e in expressions)
    assert await _fetch_state(env) == state
    # pacing ran, at 0.5 a second, on virtual time only
    [clock] = clocks
    assert sum(clock.sleeps) >= 2


async def test_two_stored_zips_with_one_key_are_ambiguous(
    env: RunEnvironment,
    eu_cellar: RegisteredSource,
    kit: "type[Kit]",
    monkeypatch: pytest.MonkeyPatch,
    pin_now: Callable[..., None],
) -> None:
    past = await _past_run(env, eu_cellar, monkeypatch)
    # another English file of the same act, stored before run N (a hand run, say)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as copy:
        for name in zipfile.ZipFile(io.BytesIO(_zip(kit, "en"))).namelist():
            copy.writestr(name, b"<other/>")
    blob = await env.blobstore.put(buffer.getvalue())
    async with env.session_factory() as session:
        started = await session.scalar(select(Run.started_at).where(Run.id == past))
    async with env.session_factory.begin() as session:
        await session.execute(
            insert(RawSnapshotRow).values(
                sha256=blob.sha256,
                blob_key=blob.key,
                size_bytes=blob.size,
                media_type="application/zip;charset=UTF-8",
                created_at=started,
            )
        )
    env.transport = NoNetwork()

    outcome = await reparse_run(env, eu_cellar, past)

    assert (outcome.run.parsed, outcome.run.failed) == (1, 1)
    stats = await _stats(env, outcome.run.run_id)
    assert stats["failures"] == {"snapshot_ambiguous": 1}
    [named] = stats["failed_documents"]
    assert (named["expression_native_id"], named["stage"]) == (f"{NOTICE}.en", "snapshot_ambiguous")
    assert "C/2026/6591|EN" in named["reason"] and blob.sha256 in named["reason"]
    assert (stats["reparse"]["by_key"], stats["reparse"]["ambiguous"]) == (1, 1)


async def test_a_document_without_a_stored_zip_is_missing(
    env: RunEnvironment,
    eu_cellar: RegisteredSource,
    api: "CellarApi",
    monkeypatch: pytest.MonkeyPatch,
    pin_now: Callable[..., None],
) -> None:
    del api.files[NOTICE, "NLD", "fmx4"]  # run N could not fetch the Dutch file at all
    past = await _past_run(env, eu_cellar, monkeypatch)
    assert (await _stats(env, past))["failures"] == {"parse": 1, "fetch": 1}
    env.transport = NoNetwork()

    outcome = await reparse_run(env, eu_cellar, past)

    assert (outcome.run.parsed, outcome.run.failed) == (1, 1)
    stats = await _stats(env, outcome.run.run_id)
    assert stats["failures"] == {"snapshot_missing": 1}
    [named] = stats["failed_documents"]
    assert named["expression_native_id"] == f"{NOTICE}.nl"
    assert "C/2026/6591|NL" in named["reason"]
    # 1 of 2 documents could not be had: above the fetch-failure limit
    assert outcome.publish.verdict is RunVerdict.QUARANTINED

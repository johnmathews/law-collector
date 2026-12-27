"""`lawc reparse` on eu_cellar (W38): failures paired with their stored ZIPs by the OJ key.

End to end on a private Postgres database. Run N is a `sparql` backfill of 2026-12-11
through the mock CELLAR whose parser fails (patched, as a parser bug would) on the
recorded OJ C notice `C/2026/6591` in English and Dutch. Its stats then lose the raw
hashes, as run 7's did beyond its first 50 failures, so the re-parse must pair each
reference with its stored ZIP by the key both carry. The re-parse's network fails on any
call, and its pacing runs on a virtual clock even though the run's own clock is real.
"""

import hashlib
import io
import json
import zipfile
from collections.abc import AsyncIterator, Callable
from datetime import date
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from lawc.blobstore import BlobStore, BlobStoreError, InMemoryBlobStore, StoredBlob
from lawc.collectors.base import ParseError, RawSnapshot
from lawc.collectors.eu_cellar.collector import EuCellarCollector
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Expression, FetchState, Run, RunKind, RunVerdict
from lawc.db.models import RawSnapshot as RawSnapshotRow
from lawc.db.models.staging import StagedItem
from lawc.db.session import create_session_factory
from lawc.fetch import ManualClock
from lawc.pipeline import DefaultVerdictProvider, default_verdict_provider, run_pipeline
from lawc.pipeline.verdicts import RunReview, Verdict, VerdictProvider
from lawc.runs import reparse
from lawc.runs.reparse import VirtualClock, reparse_run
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
def clocks(monkeypatch: pytest.MonkeyPatch) -> list[VirtualClock]:
    """Every virtual clock a re-parse makes."""
    made: list[VirtualClock] = []

    class Recorded(VirtualClock):
        __slots__ = ()

        def __init__(self) -> None:
            super().__init__()
            made.append(self)

    monkeypatch.setattr(reparse, "VirtualClock", Recorded)
    return made


class Held:
    """A verdict provider that holds every run (a re-parse waiting for review)."""

    async def judge(self, review: RunReview) -> Verdict:
        return Verdict(RunVerdict.HELD, "held for the test")


class FailingStore:
    """The blob store, except that reading `broken` fails as an unreachable store would."""

    def __init__(self, inner: BlobStore, broken: set[str]) -> None:
        self.inner, self.broken = inner, broken

    def key_for(self, sha256: str) -> str:
        return self.inner.key_for(sha256)

    async def put(self, data: bytes, *, content_type: str | None = None) -> StoredBlob:
        return await self.inner.put(data, content_type=content_type)

    async def head(self, sha256: str) -> StoredBlob | None:
        return await self.inner.head(sha256)

    async def get(self, sha256: str) -> bytes:
        if sha256 in self.broken:
            msg = "the store did not answer"
            raise BlobStoreError(msg)
        return await self.inner.get(sha256)


async def _past_run(
    env: RunEnvironment,
    eu_cellar: RegisteredSource,
    monkeypatch: pytest.MonkeyPatch,
    *,
    broken: frozenset[str] = frozenset({"en", "nl"}),
    verdicts: VerdictProvider | None = None,
    keep_other_failures: bool = True,
) -> int:
    """Run N: `broken` languages fail to parse. Its raw hashes are then lost from its
    stats, as run 7's were past its first 50 failures, so a re-parse pairs by key.
    `keep_other_failures` False drops the failures at other stages from its stats too."""
    real = EuCellarCollector.parse

    def parse(self: EuCellarCollector, raw: RawSnapshot) -> Any:
        if raw.ref.language in broken:
            msg = "a parser bug"
            raise ParseError(msg)
        return real(self, raw)

    monkeypatch.setattr(EuCellarCollector, "parse", parse)
    outcome = await run_pipeline(
        env,
        eu_cellar,
        kind=RunKind.BACKFILL,
        window=(DAY, DAY),
        route="sparql",
        verdicts=verdicts if verdicts is not None else DefaultVerdictProvider(),
    )
    monkeypatch.setattr(EuCellarCollector, "parse", real)  # the parser is fixed
    run_id = outcome.run.run_id
    async with env.session_factory() as session:
        run = await session.get(Run, run_id)
    assert run is not None
    documents = [
        {**item, "raw_sha256": None}
        for item in run.stats["failed_documents"]
        if keep_other_failures or item["stage"] in {"parse", "invalid_document"}
    ]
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
    clocks: list[VirtualClock],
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
    # pacing ran, at 1.5 s a request, on virtual time only
    [clock] = clocks
    assert clock.monotonic() >= 1.5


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
    # ... and its stats do not name that failure (past the first 50)
    past = await _past_run(env, eu_cellar, monkeypatch, keep_other_failures=False)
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


# --- round 2 ----------------------------------------------------------------------------- #


async def test_in_key_mode_documents_run_n_staged_are_not_reparsed(
    env: RunEnvironment,
    eu_cellar: RegisteredSource,
    monkeypatch: pytest.MonkeyPatch,
    pin_now: Callable[..., None],
) -> None:
    # the real health rules quarantine run N (1 of 2 failed to parse): English stays staged
    past = await _past_run(
        env, eu_cellar, monkeypatch, broken=frozenset({"nl"}), verdicts=default_verdict_provider()
    )
    async with env.session_factory() as session:
        assert await session.scalar(select(Run.verdict).where(Run.id == past)) is (
            RunVerdict.QUARANTINED
        )
    env.transport = NoNetwork()

    outcome = await reparse_run(env, eu_cellar, past)

    assert (outcome.run.discovered, outcome.run.parsed, outcome.run.failed) == (1, 1, 0)
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason
    reparse_stats = outcome.reparse["reparse"]
    assert reparse_stats["selection"] == "key"
    assert (reparse_stats["by_key"], reparse_stats["skipped_staged_by_run"]) == (1, 1)
    async with env.session_factory() as session:
        published = (await session.scalars(select(Expression.native_id))).all()
    assert published == [f"{NOTICE}.nl"]


async def test_in_key_mode_a_failure_at_another_stage_is_not_reparsed(
    env: RunEnvironment,
    eu_cellar: RegisteredSource,
    api: "CellarApi",
    monkeypatch: pytest.MonkeyPatch,
    pin_now: Callable[..., None],
) -> None:
    del api.files[NOTICE, "NLD", "fmx4"]  # run N's Dutch fetch failed, and its stats say so
    past = await _past_run(env, eu_cellar, monkeypatch)
    env.transport = NoNetwork()

    outcome = await reparse_run(env, eu_cellar, past)

    assert (outcome.run.discovered, outcome.run.parsed, outcome.run.failed) == (1, 1, 0)
    assert outcome.reparse["reparse"]["skipped_other_failures"] == 1
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason


async def test_a_held_reparse_leaves_its_files_for_the_next_reparse(
    env: RunEnvironment,
    eu_cellar: RegisteredSource,
    monkeypatch: pytest.MonkeyPatch,
    pin_now: Callable[..., None],
) -> None:
    past = await _past_run(env, eu_cellar, monkeypatch)
    env.transport = NoNetwork()
    first = await reparse_run(env, eu_cellar, past, verdicts=Held())
    assert first.publish.verdict is RunVerdict.HELD
    assert first.reparse["reparse"]["by_key"] == 2

    second = await reparse_run(env, eu_cellar, past)

    assert (second.run.parsed, second.run.failed) == (2, 0)
    assert second.reparse["reparse"]["by_key"] == 2
    assert second.publish.verdict is RunVerdict.PUBLISHABLE, second.publish.reason


@pytest.mark.parametrize("pruned", [False, True], ids=["rows-kept", "rows-pruned"])
async def test_in_key_mode_a_failed_new_version_of_a_published_expression_is_reparsed(
    env: RunEnvironment,
    eu_cellar: RegisteredSource,
    api: "CellarApi",
    kit: "type[Kit]",
    monkeypatch: pytest.MonkeyPatch,
    pin_now: Callable[..., None],
    pruned: bool,
) -> None:
    first = await run_pipeline(env, eu_cellar, kind=RunKind.BACKFILL, window=(DAY, DAY))
    assert first.publish.verdict is RunVerdict.PUBLISHABLE, first.publish.reason
    # CELLAR serves the English file again in other bytes (stored, not deflated)
    buffer = io.BytesIO()
    source = zipfile.ZipFile(io.BytesIO(_zip(kit, "en")))
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as copy:
        for name in source.namelist():
            copy.writestr(name, source.read(name))
    api.files[NOTICE, "ENG", "fmx4"] = buffer.getvalue()
    # pruned: a run N that published (the retention keeps a quarantined run's rows, and a
    # re-parse by elimination refuses a run that did not publish once its rows go)
    past = await _past_run(
        env,
        eu_cellar,
        monkeypatch,
        broken=frozenset({"en"}),
        verdicts=DefaultVerdictProvider() if pruned else default_verdict_provider(),
    )
    if pruned:
        await _prune_staged(env, past)
    env.transport = NoNetwork()

    outcome = await reparse_run(env, eu_cellar, past)

    assert (outcome.run.discovered, outcome.run.parsed, outcome.run.failed) == (1, 1, 0)
    reparse_stats = outcome.reparse["reparse"]
    # English's published file predates run N, so it keeps the new-version path
    assert (reparse_stats["new_versions"], reparse_stats["by_key"]) == (1, 1)
    # Dutch, staged by run N with the bytes the first run published: by its row, or once
    # the row is gone, by its expression, which run N's publish re-tagged
    assert (reparse_stats["skipped_staged_by_run"], reparse_stats["skipped_published_by_run"]) == (
        (0, 1) if pruned else (1, 0)
    )
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason


async def test_a_reference_with_several_oj_references_is_ambiguous(
    env: RunEnvironment,
    eu_cellar: RegisteredSource,
    api: "CellarApi",
    kit: "type[Kit]",
    monkeypatch: pytest.MonkeyPatch,
    pin_now: Callable[..., None],
) -> None:
    work = {"type": "uri", "value": f"{kit.cellar}{NOTICE}"}
    api.rows.append(
        {
            "work": work,
            "k": {"type": "literal", "value": "oj_reference"},
            "v": {"type": "literal", "value": "C/2026/6590"},
        }
    )
    past = await _past_run(env, eu_cellar, monkeypatch)
    env.transport = NoNetwork()

    outcome = await reparse_run(env, eu_cellar, past)

    stats = await _stats(env, outcome.run.run_id)
    assert stats["failures"] == {"snapshot_ambiguous": 2}
    assert all("several OJ references" in item["reason"] for item in stats["failed_documents"])
    assert stats["reparse"]["ambiguous"] == 2


async def test_a_storage_error_while_building_the_key_index_fails_the_run(
    env: RunEnvironment,
    eu_cellar: RegisteredSource,
    kit: "type[Kit]",
    monkeypatch: pytest.MonkeyPatch,
    pin_now: Callable[..., None],
) -> None:
    past = await _past_run(env, eu_cellar, monkeypatch)
    english = hashlib.sha256(_zip(kit, "en")).hexdigest()
    env.blobstore = FailingStore(env.blobstore, {english})
    env.transport = NoNetwork()

    outcome = await reparse_run(env, eu_cellar, past)

    assert outcome.run.status == "failed"
    assert outcome.run.error is not None and "key index" in outcome.run.error
    assert english in outcome.run.error
    assert outcome.run.failed == 0  # no document came out snapshot_missing
    assert outcome.publish.verdict is RunVerdict.QUARANTINED


# --- round 3 ----------------------------------------------------------------------------- #


async def test_files_staged_by_a_run_whose_publish_is_pending_stay_out_of_the_key_index(
    env: RunEnvironment,
    eu_cellar: RegisteredSource,
    monkeypatch: pytest.MonkeyPatch,
    pin_now: Callable[..., None],
) -> None:
    past = await _past_run(env, eu_cellar, monkeypatch)
    env.transport = NoNetwork()
    first = await reparse_run(env, eu_cellar, past, verdicts=Held())
    assert first.reparse["reparse"]["by_key"] == 2
    # the first re-parse succeeded and has no verdict yet: its publish is pending
    async with env.session_factory.begin() as session:
        await session.execute(
            update(Run).where(Run.id == first.run.run_id).values(verdict=None, verdict_reason=None)
        )

    second = await reparse_run(env, eu_cellar, past)

    stats = await _stats(env, second.run.run_id)
    assert stats["reparse"]["by_key"] == 0
    assert stats["reparse"]["candidates"] == 0
    assert stats["failures"] == {"snapshot_missing": 2}
    assert second.publish.verdict is RunVerdict.QUARANTINED


# --- run N's staged rows gone (the staging retention) ------------------------------------ #


async def _prune_staged(env: RunEnvironment, run_id: int) -> None:
    """Delete run N's staged rows, as the hourly retention does once N is past its cutoff
    and is not its source's latest published run (eu_cellar's run 7 by 2026-12-22)."""
    async with env.session_factory.begin() as session:
        await session.execute(delete(StagedItem).where(StagedItem.run_id == run_id))


async def _store_other_english_zip(env: RunEnvironment, kit: "type[Kit]", run_id: int) -> str:
    """Another English file of the act, stored while run N ran, that nothing refers to."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as copy:
        for name in zipfile.ZipFile(io.BytesIO(_zip(kit, "en"))).namelist():
            copy.writestr(name, b"<other/>")
    blob = await env.blobstore.put(buffer.getvalue())
    async with env.session_factory() as session:
        started = await session.scalar(select(Run.started_at).where(Run.id == run_id))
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
    return blob.sha256


@pytest.mark.parametrize("pruned", [False, True], ids=["rows-kept", "rows-pruned"])
async def test_in_key_mode_a_published_run_s_documents_stay_out_with_or_without_its_rows(
    env: RunEnvironment,
    eu_cellar: RegisteredSource,
    monkeypatch: pytest.MonkeyPatch,
    pin_now: Callable[..., None],
    pruned: bool,
) -> None:
    # run 7's shape: published despite its parse failures (English published, Dutch
    # failed); then, or not, its staged rows deleted by the retention before the re-parse
    past = await _past_run(env, eu_cellar, monkeypatch, broken=frozenset({"nl"}))
    if pruned:
        await _prune_staged(env, past)
    env.transport = NoNetwork()

    outcome = await reparse_run(env, eu_cellar, past)

    assert (outcome.run.discovered, outcome.run.parsed, outcome.run.failed) == (1, 1, 0)
    reparse_stats = outcome.reparse["reparse"]
    assert reparse_stats["selection"] == "key"
    # English is run N's own either way: by its staged row, or by its published file
    # having been stored during run N
    assert (reparse_stats["skipped_staged_by_run"], reparse_stats["skipped_published_by_run"]) == (
        (0, 1) if pruned else (1, 0)
    )
    assert (reparse_stats["new_versions"], reparse_stats["by_key"]) == (0, 1)
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason
    async with env.session_factory() as session:
        published = (
            await session.scalars(select(Expression.native_id).order_by(Expression.native_id))
        ).all()
    assert published == [f"{NOTICE}.en", f"{NOTICE}.nl"]


@pytest.mark.parametrize("pruned", [False, True], ids=["rows-kept", "rows-pruned"])
async def test_another_file_with_a_published_document_s_key_is_no_new_version_once_rows_go(
    env: RunEnvironment,
    eu_cellar: RegisteredSource,
    kit: "type[Kit]",
    monkeypatch: pytest.MonkeyPatch,
    pin_now: Callable[..., None],
    pruned: bool,
) -> None:
    # An unreferenced English file stored during run N shares the published English
    # document's key. Before the fix, with run N's rows gone, the key paired English with
    # it as a new version, which failed to parse and quarantined the whole re-parse.
    past = await _past_run(env, eu_cellar, monkeypatch, broken=frozenset({"nl"}))
    async with env.session_factory() as session:
        published_english = await session.scalar(
            select(Expression.raw_sha256).where(Expression.native_id == f"{NOTICE}.en")
        )
    await _store_other_english_zip(env, kit, past)
    if pruned:
        await _prune_staged(env, past)
    env.transport = NoNetwork()

    outcome = await reparse_run(env, eu_cellar, past)

    assert (outcome.run.discovered, outcome.run.parsed, outcome.run.failed) == (1, 1, 0)
    reparse_stats = outcome.reparse["reparse"]
    assert reparse_stats["new_versions"] == 0
    assert reparse_stats["skipped_published_by_run"] == (1 if pruned else 0)
    assert reparse_stats["by_key"] == 1  # Dutch
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason
    async with env.session_factory() as session:
        english = await session.scalar(
            select(Expression.raw_sha256).where(Expression.native_id == f"{NOTICE}.en")
        )
    assert english == published_english


async def test_an_older_file_of_an_expression_updated_since_is_no_new_version(
    env: RunEnvironment,
    eu_cellar: RegisteredSource,
    api: "CellarApi",
    kit: "type[Kit]",
    monkeypatch: pytest.MonkeyPatch,
    pin_now: Callable[..., None],
) -> None:
    # Run N publishes English with file A (Dutch fails). A later run gets English in other
    # bytes, C, and publishes them in place (Dutch still fails there). Run N's rows go.
    # A is now unreferenced, stored during run N, with English's key; C is newer than run
    # N, and English carries the later run's id. A must not be taken as a new version:
    # a new version is newer than what is published.
    past = await _past_run(env, eu_cellar, monkeypatch, broken=frozenset({"nl"}))
    buffer = io.BytesIO()
    source = zipfile.ZipFile(io.BytesIO(_zip(kit, "en")))
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as copy:
        for name in source.namelist():
            copy.writestr(name, source.read(name))
    api.files[NOTICE, "ENG", "fmx4"] = buffer.getvalue()
    real = EuCellarCollector.parse

    def parse(self: EuCellarCollector, raw: RawSnapshot) -> Any:
        if raw.ref.language == "nl":
            msg = "still a parser bug"
            raise ParseError(msg)
        return real(self, raw)

    monkeypatch.setattr(EuCellarCollector, "parse", parse)
    later = await run_pipeline(
        env,
        eu_cellar,
        kind=RunKind.BACKFILL,
        window=(DAY, DAY),
        route="sparql",
        verdicts=DefaultVerdictProvider(),
    )
    monkeypatch.setattr(EuCellarCollector, "parse", real)
    assert later.publish.verdict is RunVerdict.PUBLISHABLE, later.publish.reason
    newer = hashlib.sha256(buffer.getvalue()).hexdigest()
    async with env.session_factory() as session:
        english = (
            await session.execute(
                select(Expression.raw_sha256, Expression.run_id).where(
                    Expression.native_id == f"{NOTICE}.en"
                )
            )
        ).one()
    assert tuple(english) == (newer, later.run.run_id)  # updated in place
    await _prune_staged(env, past)
    env.transport = NoNetwork()

    outcome = await reparse_run(env, eu_cellar, past)

    reparse_stats = outcome.reparse["reparse"]
    assert (reparse_stats["new_versions"], reparse_stats["already_published"]) == (0, 1)
    assert reparse_stats["by_key"] == 1  # Dutch, still re-parsed
    assert (outcome.run.discovered, outcome.run.parsed, outcome.run.failed) == (1, 1, 0)
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason
    async with env.session_factory() as session:
        assert (
            await session.scalar(
                select(Expression.raw_sha256).where(Expression.native_id == f"{NOTICE}.en")
            )
            == newer
        )

"""`reparse_run` (W38): a past run's parse failures, re-parsed from storage, as a new run.

On a private Postgres database with the toy source. Run N is a backfill whose parser
fails on one document (the toy parser is patched to fail on it, as a parser bug would);
the patch is then removed, as a fix would be. The re-parse runs with a "network" that
fails on any call, and with httpx's real network transport made to fail too, so a test
passes only if no request leaves the process: discovery is answered from `fetch_state`
and the blob store, the document from the raw file run N recorded.
"""

import re
import shlex
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

import httpx2
import pytest
from prometheus_client import REGISTRY
from sqlalchemy import delete, func, insert, select, update

from lawc import cli
from lawc.blobstore import BlobStoreError, InMemoryBlobStore
from lawc.collectors.base import DocRef, ParseError, RawSnapshot
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Expression, FetchState, Run, RunKind, RunStatus, RunVerdict, Source
from lawc.db.models import RawSnapshot as RawSnapshotRow
from lawc.db.models.staging import StagedItem
from lawc.fetch import FetchOutcome, FetchResult, request_key
from lawc.pipeline import DefaultVerdictProvider, run_pipeline
from lawc.runs.fetch_state import DbFetchState
from lawc.runs.locking import SourceBusyError, source_lock
from lawc.runs.reparse import (
    MAX_NAMED,
    SNAPSHOT_MISSING,
    NotStoredError,
    PastRun,
    ReadOnlyBlobStore,
    ReparsePlan,
    ReparseRefusedError,
    StoredResponses,
    VirtualClock,
    _complete,
    _Stored,
    load_past_run,
    reparse_run,
)
from lawc.runs.service import MAX_FAILED_SNAPSHOTS, RunEnvironment, ensure_source, run_source

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi

WINDOW = (date(2026, 1, 1), date(2026, 1, 31))
TOY_HOST = "toy.example.test"
FEED = "https://toy.example.test/all?from=2026-01-01&to=2026-01-31"
B_VERSION = "B@2026-01-01"


class NoNetwork(httpx2.AsyncBaseTransport):
    """The network for a re-parse: any request fails the test."""

    def __init__(self) -> None:
        self.calls: list[httpx2.Request] = []

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.calls.append(request)
        msg = f"a re-parse sent a request: {request.method} {request.url}"
        raise AssertionError(msg)


@pytest.fixture
def no_network(monkeypatch: pytest.MonkeyPatch) -> NoNetwork:
    """`NoNetwork` as the run's transport; httpx's own network transport fails too."""

    async def refuse(self: object, request: httpx2.Request) -> httpx2.Response:
        msg = f"a request reached the network: {request.url}"
        raise AssertionError(msg)

    monkeypatch.setattr(httpx2.AsyncHTTPTransport, "handle_async_request", refuse)
    return NoNetwork()


BreakParser = Callable[[set[str]], None]


@pytest.fixture
def break_parser(toy: RegisteredSource, monkeypatch: pytest.MonkeyPatch) -> Iterator[BreakParser]:
    """`break_parser({"B"})` makes the toy parser fail on those ids; `set()` fixes it."""
    real = toy.collector_class.parse
    broken: set[str] = set()

    def parse(self: Any, raw: RawSnapshot) -> Any:
        if raw.ref.native_id in broken:
            msg = f"a parser bug on {raw.ref.native_id}"
            raise ParseError(msg)
        return real(self, raw)

    monkeypatch.setattr(toy.collector_class, "parse", parse)

    def set_broken(ids: set[str]) -> None:
        broken.clear()
        broken.update(ids)

    yield set_broken


async def _past_run(
    env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", break_parser: BreakParser
) -> int:
    """Run N: a backfill of A, B and C that fails to parse B and publishes A and C."""
    for name in ("A", "B", "C"):
        toy_api.add(name, version=f"{name}@2026-01-01")
    break_parser({"B"})
    outcome = await run_pipeline(
        env,
        toy,
        kind=RunKind.BACKFILL,
        window=WINDOW,
        route="all",
        verdicts=DefaultVerdictProvider(),  # publishes despite the failure
    )
    assert (outcome.run.parsed, outcome.run.failed) == (2, 1)
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE
    break_parser(set())  # the parser is fixed
    return outcome.run.run_id


async def _run(env: RunEnvironment, run_id: int) -> Run:
    async with env.session_factory() as session:
        run = await session.get(Run, run_id)
    assert run is not None
    return run


async def _fetch_state(env: RunEnvironment) -> list[tuple[Any, ...]]:
    async with env.session_factory() as session:
        rows = await session.execute(select(FetchState).order_by(FetchState.url))
        return [
            (s.source_id, s.url, s.etag, s.raw_sha256, s.last_outcome, s.last_fetched_at)
            for (s,) in rows
        ]


async def _count(env: RunEnvironment, model: Any) -> int:
    async with env.session_factory() as session:
        return int(await session.scalar(select(func.count()).select_from(model)) or 0)


async def _set_stats(env: RunEnvironment, run_id: int, **changes: Any) -> None:
    run = await _run(env, run_id)
    async with env.session_factory.begin() as session:
        await session.execute(
            update(Run).where(Run.id == run_id).values(stats={**run.stats, **changes})
        )


def _metric(name: str, labels: dict[str, str]) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


# --- the re-parse ---------------------------------------------------------------------- #


async def test_a_stored_failure_is_reparsed_and_published_with_no_request(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    break_parser: BreakParser,
    no_network: NoNetwork,
    blobstore: InMemoryBlobStore,
) -> None:
    past = await _past_run(run_env, toy, toy_api, break_parser)
    state_before = await _fetch_state(run_env)
    snapshots_before, writes_before = await _count(run_env, RawSnapshotRow), blobstore.writes
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past)

    assert no_network.calls == []
    run = outcome.run
    assert (run.kind, run.status, run.window) == (RunKind.BACKFILL, "succeeded", WINDOW)
    assert (run.discovered, run.fetched, run.parsed, run.failed) == (1, 1, 1, 0)
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason
    stats = (await _run(run_env, run.run_id)).stats
    assert stats["reparse_of"] == past
    assert stats["route"] == "all"
    assert stats["reparse"] | {"unpaired": None} == {
        "of_run": past,
        "selection": "recorded",
        "by_recorded_hash": 1,
        "by_key": 0,
        "missing": 0,
        "ambiguous": 0,
        "unpaired": None,
        "new_versions": 0,
        "already_published": 0,
        "skipped_not_failed": 2,
        "skipped_staged_by_run": 0,
        "skipped_published_by_run": 0,
        "skipped_other_failures": 0,
        "withdrawals_skipped": 0,
        "candidates": None,
        "keyless_candidates": 0,
        "not_rediscovered": {"count": 0, "expressions": []},
        "discovery_served": 1,
        "discovery_newer_than_run": {"count": 0, "urls": []},
    }
    async with run_env.session_factory() as session:
        published = (await session.execute(select(Expression.native_id, Expression.run_id))).all()
    assert sorted(published) == sorted(
        [("A@2026-01-01", past), (B_VERSION, run.run_id), ("C@2026-01-01", past)]
    )
    # condition 1: nothing about the source changed
    assert await _fetch_state(run_env) == state_before
    assert await _count(run_env, RawSnapshotRow) == snapshots_before
    assert blobstore.writes == writes_before


async def test_neither_a_backfill_nor_a_reparse_publishes_more_than_the_first_batch(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    break_parser: BreakParser,
    batch_of_two: str,
) -> None:
    """The backfill published the two that it could read. Reading the third one again makes three,
    and so does a second backfill of the same days."""
    past = await _past_run(run_env, toy, toy_api, break_parser)
    again = await reparse_run(run_env, toy, past)
    backfill = await run_pipeline(run_env, toy, kind=RunKind.BACKFILL, window=WINDOW, route="all")
    for outcome in (again, backfill):
        assert outcome.publish.verdict is RunVerdict.HELD
        assert outcome.publish.reason.startswith(batch_of_two)
    assert await _count(run_env, Expression) == 2


async def test_the_reparse_keeps_the_failed_document_s_provenance(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    break_parser: BreakParser,
    no_network: NoNetwork,
) -> None:
    past = await _past_run(run_env, toy, toy_api, break_parser)
    [failed] = (await _run(run_env, past)).stats["failed_documents"]
    run_env.transport = no_network

    await reparse_run(run_env, toy, past)

    async with run_env.session_factory() as session:
        expression = await session.scalar(
            select(Expression).where(Expression.native_id == B_VERSION)
        )
        stored = await session.get(RawSnapshotRow, failed["raw_sha256"])
    assert expression is not None and stored is not None
    assert expression.raw_sha256 == failed["raw_sha256"]
    assert expression.retrieved_at == stored.created_at
    assert expression.source_url == "https://toy.example.test/docs/B.json"


async def test_a_reparse_sends_nothing_to_the_fetch_metrics(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    break_parser: BreakParser,
    no_network: NoNetwork,
) -> None:
    past = await _past_run(run_env, toy, toy_api, break_parser)
    run_env.transport = no_network
    requests = {"host": TOY_HOST, "status_class": "2xx"}
    results = {"host": TOY_HOST, "outcome": "ok"}
    before = (
        _metric("lawc_fetch_requests_total", requests),
        _metric("lawc_fetch_results_total", results),
    )

    outcome = await reparse_run(run_env, toy, past)

    assert outcome.run.parsed == 1
    assert (
        _metric("lawc_fetch_requests_total", requests),
        _metric("lawc_fetch_results_total", results),
    ) == before


async def test_the_new_run_is_judged_by_the_health_rules(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    break_parser: BreakParser,
    no_network: NoNetwork,
) -> None:
    past = await _past_run(run_env, toy, toy_api, break_parser)
    break_parser({"B"})  # the parser is still broken
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past)

    assert outcome.run.failed == 1
    assert outcome.publish.verdict is RunVerdict.QUARANTINED
    assert "failed to parse" in outcome.publish.reason
    run = await _run(run_env, outcome.run.run_id)
    assert run.stats["failures"] == {"parse": 1}
    assert run.stats["failed_snapshots"] == [
        [B_VERSION, run.stats["failed_documents"][0]["raw_sha256"]]
    ]
    async with run_env.session_factory() as session:
        assert (
            await session.scalar(select(Expression).where(Expression.native_id == B_VERSION))
            is None
        )


async def test_a_snapshot_missing_from_storage_is_a_counted_failure(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    break_parser: BreakParser,
    no_network: NoNetwork,
) -> None:
    past = await _past_run(run_env, toy, toy_api, break_parser)
    gone = "f" * 64
    run = await _run(run_env, past)
    documents = [{**item, "raw_sha256": gone} for item in run.stats["failed_documents"]]
    await _set_stats(
        run_env, past, failed_documents=documents, failed_snapshots=[[B_VERSION, gone]]
    )
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past)

    assert (outcome.run.discovered, outcome.run.fetched, outcome.run.failed) == (1, 0, 1)
    stats = (await _run(run_env, outcome.run.run_id)).stats
    assert stats["failures"] == {"snapshot_missing": 1}
    [failed] = stats["failed_documents"]
    assert (failed["expression_native_id"], failed["stage"]) == (B_VERSION, "snapshot_missing")
    assert gone in failed["reason"]
    assert stats["reparse"]["missing"] == 1
    assert stats["reparse"]["unpaired"] == [
        {"native_id": "B", "expression_native_id": B_VERSION, "stage": "snapshot_missing"}
    ]
    # 1 of 1 documents could not be had: the fetch-failure check quarantines the run
    assert outcome.publish.verdict is RunVerdict.QUARANTINED
    assert "could not be fetched" in outcome.publish.reason


async def test_without_a_recorded_hash_or_a_pairing_key_the_document_is_missing(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    break_parser: BreakParser,
    no_network: NoNetwork,
) -> None:
    past = await _past_run(run_env, toy, toy_api, break_parser)
    await _set_stats(run_env, past, failed_documents=[], failed_snapshots=[])
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past)

    stats = (await _run(run_env, outcome.run.run_id)).stats
    assert stats["failures"] == {"snapshot_missing": 1}
    assert "has no pairing key" in stats["failed_documents"][0]["reason"]


async def test_two_recorded_files_for_one_document_are_ambiguous(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    break_parser: BreakParser,
    no_network: NoNetwork,
) -> None:
    past = await _past_run(run_env, toy, toy_api, break_parser)
    [failed] = (await _run(run_env, past)).stats["failed_documents"]
    other = "e" * 64
    await _set_stats(
        run_env, past, failed_snapshots=[[B_VERSION, failed["raw_sha256"]], [B_VERSION, other]]
    )
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past)

    stats = (await _run(run_env, outcome.run.run_id)).stats
    assert stats["failures"] == {"snapshot_ambiguous": 1}
    [named] = stats["failed_documents"]
    assert named["stage"] == "snapshot_ambiguous"
    assert failed["raw_sha256"] in named["reason"] and other in named["reason"]
    assert stats["reparse"]["ambiguous"] == 1


async def test_a_discovery_response_stored_after_the_run_is_counted_and_named(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    break_parser: BreakParser,
    no_network: NoNetwork,
) -> None:
    past = await _past_run(run_env, toy, toy_api, break_parser)
    async with run_env.session_factory.begin() as session:
        await session.execute(
            update(FetchState)
            .where(FetchState.url == FEED)
            .values(last_fetched_at=func.now() + func.make_interval(0, 0, 0, 1))
        )
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past)

    assert outcome.run.parsed == 1
    stats = (await _run(run_env, outcome.run.run_id)).stats
    assert stats["reparse"]["discovery_newer_than_run"] == {"count": 1, "urls": [FEED]}


# --- refusals -------------------------------------------------------------------------- #


async def _refused(env: RunEnvironment, toy: RegisteredSource, run_id: int, words: str) -> None:
    runs = await _count(env, Run)
    with pytest.raises(ReparseRefusedError, match=words):
        await reparse_run(env, toy, run_id)
    assert await _count(env, Run) == runs  # nothing written


async def test_an_unknown_run_is_refused(run_env: RunEnvironment, toy: RegisteredSource) -> None:
    await _refused(run_env, toy, 999, "there is no run 999")


async def test_a_run_of_another_source_is_refused(
    run_env: RunEnvironment, toy: RegisteredSource
) -> None:
    async with run_env.session_factory.begin() as session:
        other = await session.scalar(
            insert(Source).values(key="other", name="Other", jurisdiction="XX").returning(Source.id)
        )
        run_id = await session.scalar(
            insert(Run)
            .values(
                source_id=other,
                kind=RunKind.BACKFILL,
                status=RunStatus.SUCCEEDED,
                finished_at=func.now(),
                stats={"failures": {"parse": 1}},
            )
            .returning(Run.id)
        )
    assert run_id is not None
    await _refused(run_env, toy, run_id, "is a run of other, not of toy_source")


async def test_an_unfinished_run_is_refused(run_env: RunEnvironment, toy: RegisteredSource) -> None:
    source_id = await ensure_source(run_env, toy)
    async with run_env.session_factory.begin() as session:
        run_id = await session.scalar(
            insert(Run)
            .values(
                source_id=source_id,
                kind=RunKind.BACKFILL,
                stats={"window": ["2026-01-01", "2026-01-31"], "failures": {"parse": 1}},
            )
            .returning(Run.id)
        )
    assert run_id is not None
    await _refused(run_env, toy, run_id, "has not finished")


async def test_a_run_without_parse_failures_is_refused(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A", version="A@2026-01-01")
    toy_api.add("GONE")
    toy_api.statuses["GONE"] = 404  # a fetch failure is not a parse failure
    outcome = await run_source(run_env, toy, kind=RunKind.BACKFILL, window=WINDOW)
    assert outcome.failed == 1
    await _refused(run_env, toy, outcome.run_id, "has no parse failures")


async def test_a_run_without_a_window_is_refused(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("BROKEN", b"{not json")
    outcome = await run_source(run_env, toy, kind=RunKind.MANUAL)
    assert outcome.failed == 1
    await _refused(run_env, toy, outcome.run_id, "has no window")


async def test_a_reparse_cannot_be_reparsed(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    break_parser: BreakParser,
    no_network: NoNetwork,
) -> None:
    past = await _past_run(run_env, toy, toy_api, break_parser)
    break_parser({"B"})
    run_env.transport = no_network
    first = await reparse_run(run_env, toy, past)
    assert first.run.failed == 1  # it has a parse failure, and is still refused
    await _refused(run_env, toy, first.run.run_id, f"itself a re-parse of run {past}")


async def test_a_reparse_waits_for_no_one_while_the_source_is_busy(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    break_parser: BreakParser,
    no_network: NoNetwork,
) -> None:
    past = await _past_run(run_env, toy, toy_api, break_parser)
    run_env.transport = no_network
    source_id = await ensure_source(run_env, toy)
    runs = await _count(run_env, Run)
    async with source_lock(run_env.engine, source_id, toy.key):
        with pytest.raises(SourceBusyError):
            await reparse_run(run_env, toy, past)
    assert await _count(run_env, Run) == runs


# --- the pieces ------------------------------------------------------------------------ #


async def test_stored_responses_answer_only_a_get_of_a_stored_url(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    break_parser: BreakParser,
) -> None:
    past = await _past_run(run_env, toy, toy_api, break_parser)
    run = await _run(run_env, past)
    assert run.finished_at is not None
    transport = StoredResponses(
        run_env.session_factory, run.source_id, run_env.blobstore, run.finished_at
    )
    async with httpx2.AsyncClient(transport=transport) as client:
        answer = await client.get(FEED)
        assert answer.status_code == 200
        assert answer.headers["content-type"] == "application/json"
        assert [item["id"] for item in answer.json()["items"]] == ["A", "B", "C"]
        with pytest.raises(NotStoredError, match="no stored response"):
            await client.get("https://toy.example.test/all?from=2026-02-01&to=2026-02-28")
        with pytest.raises(NotStoredError, match="no stored response for POST"):
            await client.post(FEED, content=b"{}")
        with pytest.raises(NotStoredError, match="no JSON"):
            await client.post(FEED, content=b"<x/>")
        with pytest.raises(NotStoredError, match="refusing PUT"):
            await client.put(FEED, content=b"{}")
    assert (transport.served, transport.newer, transport.newer_urls) == (1, 0, [])


async def test_stored_responses_answer_a_post_by_its_body(
    run_env: RunEnvironment, toy: RegisteredSource, blobstore: InMemoryBlobStore
) -> None:
    source_id = await ensure_source(run_env, toy)
    state, url = DbFetchState(run_env.session_factory, source_id), "https://toy.example.test/q"
    first, second = {"chapter": 1, "on": 2}, {"chapter": 2, "on": 2}
    answers = {
        request_key(url): b"got",
        request_key(url, first): b"1",
        request_key(url, second): b"2",
    }
    for key, answer in answers.items():
        blob = await blobstore.put(answer)
        await state.record(
            FetchResult(
                url,
                url,
                FetchOutcome.OK,
                200,
                "OK",
                1,
                datetime.now(UTC),
                blob=blob,
                request_key=key,
            )
        )
    now = datetime.now(UTC) + timedelta(minutes=1)
    transport = StoredResponses(run_env.session_factory, source_id, blobstore, now)
    async with httpx2.AsyncClient(transport=transport) as client:
        assert (await client.post(url, json={"on": 2, "chapter": 1})).content == b"1"
        assert (await client.post(url, json=second)).content == b"2"
        assert (await client.get(url)).content == b"got"
        with pytest.raises(NotStoredError, match="no stored response for POST"):
            await client.post(url, json={"chapter": 3})

        # The document's own recorded file answers the one POST to its address, also twice.
        recorded = await blobstore.put(b"recorded")
        file = _Stored(recorded.sha256, recorded.key, "text/plain", now)
        with transport.pinned(url, file):
            assert (await client.post(url, json=first)).content == b"recorded"
            assert (await client.post(url, json=first)).content == b"recorded"
            with pytest.raises(NotStoredError, match="two different requests"):
                await client.post(url, json=second)
        with transport.pinned(url, file):
            assert (await client.post(url, json=second)).content == b"recorded"


async def test_stored_responses_refuse_a_body_missing_from_the_blob_store(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    break_parser: BreakParser,
) -> None:
    past = await _past_run(run_env, toy, toy_api, break_parser)
    run = await _run(run_env, past)
    assert run.finished_at is not None
    empty = InMemoryBlobStore()
    transport = StoredResponses(run_env.session_factory, run.source_id, empty, run.finished_at)
    async with httpx2.AsyncClient(transport=transport) as client:
        with pytest.raises(NotStoredError, match="not in the blob store"):
            await client.get(FEED)


async def test_the_read_only_store_reads_and_never_writes() -> None:
    inner = InMemoryBlobStore()
    stored = await inner.put(b"kept")
    store = ReadOnlyBlobStore(inner)
    again = await store.put(b"kept")
    assert (again.sha256, again.created) == (stored.sha256, False)
    assert await store.get(stored.sha256) == b"kept"
    assert await store.head(stored.sha256) == again
    assert store.key_for(stored.sha256) == inner.key_for(stored.sha256)
    with pytest.raises(BlobStoreError, match="stores nothing"):
        await store.put(b"new")
    assert inner.writes == 1


def test_the_unpaired_documents_named_are_capped() -> None:
    plan = ReparsePlan(env=cast(Any, None), past=cast(Any, None), transport=cast(Any, None))
    for number in range(MAX_NAMED + 3):
        ref = DocRef(native_id=f"W{number}", url="https://toy.example.test/x")
        error = plan._unavailable(ref, SNAPSHOT_MISSING, "gone")
        assert error.stage == SNAPSHOT_MISSING
    assert (plan.missing, len(plan.unpaired)) == (MAX_NAMED + 3, MAX_NAMED)


async def test_a_run_whose_route_is_gone_is_refused(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", break_parser: BreakParser
) -> None:
    past = await _past_run(run_env, toy, toy_api, break_parser)
    await _set_stats(run_env, past, route="retired")
    await _refused(run_env, toy, past, "route 'retired' is not a route of toy_source")


async def test_a_backfill_without_a_route_is_reparsed_through_the_default_one(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    break_parser: BreakParser,
    no_network: NoNetwork,
) -> None:
    past = await _past_run(run_env, toy, toy_api, break_parser)
    await _set_stats(run_env, past, route="changes")  # what a backfill without --route records
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past)

    assert outcome.run.parsed == 1
    assert outcome.summary()["reparse_of"] == past


# --- round 2: only run N's parse failures, new versions, a failed run, the clock -------- #


async def test_a_quarantined_run_s_good_documents_are_not_reparsed(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    break_parser: BreakParser,
    no_network: NoNetwork,
) -> None:
    for name in ("A", "B", "C"):
        toy_api.add(name, version=f"{name}@2026-01-01")
    break_parser({"B"})
    past = await run_pipeline(run_env, toy, kind=RunKind.BACKFILL, window=WINDOW, route="all")
    # the real health rules: 1 of 3 failed to parse, so run N is quarantined; A and C
    # stay staged, unpublished
    assert past.publish.verdict is RunVerdict.QUARANTINED, past.publish.reason
    break_parser(set())
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past.run.run_id)

    assert (outcome.run.discovered, outcome.run.parsed, outcome.run.failed) == (1, 1, 0)
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason
    reparse = outcome.reparse["reparse"]
    assert reparse["selection"] == "recorded"
    assert (reparse["by_recorded_hash"], reparse["skipped_not_failed"]) == (1, 2)
    async with run_env.session_factory() as session:
        published = (await session.scalars(select(Expression.native_id))).all()
    assert published == [B_VERSION]


async def test_a_failed_new_version_of_a_published_expression_is_reparsed(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    break_parser: BreakParser,
    no_network: NoNetwork,
) -> None:
    for name in ("A", "B", "C"):
        toy_api.add(name, version=f"{name}@2026-01-01")
    first = await run_pipeline(run_env, toy, kind=RunKind.BACKFILL, window=WINDOW, route="all")
    assert first.publish.verdict is RunVerdict.PUBLISHABLE
    toy_api.documents["B"] = toy_api.document("B", text="Nieuwe tekst.")  # same id, new bytes
    break_parser({"B"})
    past = await run_pipeline(
        run_env,
        toy,
        kind=RunKind.BACKFILL,
        window=WINDOW,
        route="all",
        verdicts=DefaultVerdictProvider(),
    )
    break_parser(set())
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past.run.run_id)

    assert (outcome.run.discovered, outcome.run.parsed) == (1, 1)
    reparse = outcome.reparse["reparse"]
    assert (reparse["new_versions"], reparse["already_published"]) == (1, 0)
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason
    assert outcome.publish.changes.changed == 1


async def test_a_failure_published_since_with_the_same_file_is_not_reparsed(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    break_parser: BreakParser,
    no_network: NoNetwork,
) -> None:
    for name in ("A", "B", "C"):
        toy_api.add(name, version=f"{name}@2026-01-01")
    await run_pipeline(run_env, toy, kind=RunKind.BACKFILL, window=WINDOW, route="all")
    break_parser({"B"})  # the same bytes as published, failing in run N
    past = await run_pipeline(
        run_env,
        toy,
        kind=RunKind.BACKFILL,
        window=WINDOW,
        route="all",
        verdicts=DefaultVerdictProvider(),
    )
    break_parser(set())
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past.run.run_id)

    assert outcome.run.discovered == 0
    assert outcome.reparse["reparse"]["already_published"] == 1


async def test_a_failed_run_is_refused(run_env: RunEnvironment, toy: RegisteredSource) -> None:
    source_id = await ensure_source(run_env, toy)
    async with run_env.session_factory.begin() as session:
        run_id = await session.scalar(
            insert(Run)
            .values(
                source_id=source_id,
                kind=RunKind.BACKFILL,
                status=RunStatus.FAILED,
                finished_at=func.now(),
                stats={"window": ["2026-01-01", "2026-01-31"], "failures": {"parse": 1}},
            )
            .returning(Run.id)
        )
    assert run_id is not None
    await _refused(run_env, toy, run_id, "did not succeed")


async def test_the_virtual_clock_moves_only_when_slept_on_and_keeps_no_list() -> None:
    clock = VirtualClock()
    start = clock.monotonic()
    await clock.sleep(2.0)
    await clock.sleep(-1.0)
    assert clock.monotonic() - start == 2.0
    assert not hasattr(clock, "sleeps")
    assert VirtualClock.__slots__ == ("now",)


@pytest.mark.parametrize(
    ("snapshots", "parse_failures", "complete"),
    [
        ([["B", "a" * 64]], 1, True),
        ([["B", "a" * 64]], 2, False),  # one failure not named: select by elimination
        ([], 1, False),  # a run from before W38
        ([[None, "a" * 64]], 1, False),  # a failure without an expression id
        ([["B", "a" * 64]] * MAX_FAILED_SNAPSHOTS, MAX_FAILED_SNAPSHOTS, False),  # at the cap
    ],
)
def test_failed_snapshots_are_complete_only_when_they_name_every_parse_failure(
    snapshots: list[list[str | None]], parse_failures: int, complete: bool
) -> None:
    assert _complete({"failed_snapshots": snapshots}, parse_failures) is complete


# --- round 3: a recorded failure the replay does not rediscover ------------------------- #


async def test_a_recorded_failure_the_replay_does_not_rediscover_is_counted_and_named(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    break_parser: BreakParser,
    no_network: NoNetwork,
) -> None:
    past = await _past_run(run_env, toy, toy_api, break_parser)
    # the feed is fetched again after run N, without B: its stored response no longer lists B
    toy_api.items = [item for item in toy_api.items if item["id"] != "B"]
    await run_pipeline(
        run_env,
        toy,
        kind=RunKind.BACKFILL,
        window=WINDOW,
        route="all",
        verdicts=DefaultVerdictProvider(),
    )
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past)  # judged by the real health rules

    reparse = outcome.reparse["reparse"]
    assert reparse["selection"] == "recorded"
    assert reparse["discovery_newer_than_run"]["count"] == 1
    assert reparse["skipped_not_failed"] == 2
    assert reparse["not_rediscovered"] == {"count": 1, "expressions": [B_VERSION]}
    assert (outcome.run.discovered, outcome.run.fetched, outcome.run.failed) == (1, 0, 1)
    stats = (await _run(run_env, outcome.run.run_id)).stats
    assert stats["failures"] == {"not_rediscovered": 1}
    [failed] = stats["failed_documents"]
    assert (failed["native_id"], failed["expression_native_id"], failed["stage"]) == (
        "B",
        B_VERSION,
        "not_rediscovered",
    )
    assert failed["url"] == f"https://{TOY_HOST}/docs/B.json"
    assert f"run {past}" in failed["reason"] and "did not list it" in failed["reason"]
    assert outcome.publish.verdict is RunVerdict.QUARANTINED, outcome.publish.reason
    assert "could not be fetched" in outcome.publish.reason


async def test_in_key_mode_a_named_failure_the_replay_does_not_rediscover_is_counted(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    break_parser: BreakParser,
    no_network: NoNetwork,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    past = await _past_run(run_env, toy, toy_api, break_parser)
    await _set_stats(run_env, past, failed_snapshots=[])  # B is named in failed_documents only
    real = toy.collector_class.backfill

    async def backfill(self: Any, start: date, end: date, *, route: str | None = None) -> Any:
        async for ref in real(self, start, end, route=route):
            if ref.native_id != "B":  # today's collector leaves B out
                yield ref

    monkeypatch.setattr(toy.collector_class, "backfill", backfill)
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past)

    reparse = outcome.reparse["reparse"]
    assert reparse["selection"] == "key"
    assert reparse["skipped_staged_by_run"] == 2  # A and C
    assert reparse["not_rediscovered"] == {"count": 1, "expressions": [B_VERSION]}
    stats = (await _run(run_env, outcome.run.run_id)).stats
    assert stats["failures"] == {"not_rediscovered": 1}
    assert stats["failed_documents"][0]["expression_native_id"] == B_VERSION
    assert outcome.publish.verdict is RunVerdict.QUARANTINED, outcome.publish.reason


async def test_a_rediscovered_or_published_failure_is_not_counted_as_lost(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    break_parser: BreakParser,
    no_network: NoNetwork,
) -> None:
    past = await _past_run(run_env, toy, toy_api, break_parser)
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past)

    assert outcome.reparse["reparse"]["not_rediscovered"] == {"count": 0, "expressions": []}
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE


def test_the_documents_not_rediscovered_named_are_capped() -> None:
    recorded = {f"E{number}": frozenset({"a" * 64}) for number in range(MAX_NAMED + 3)}
    past = PastRun(
        id=7,
        source_id=1,
        started_at=datetime(2026, 1, 1, tzinfo=UTC),
        finished_at=datetime(2026, 1, 2, tzinfo=UTC),
        route=None,
        window=WINDOW,
        parse_failures=len(recorded),
        recorded=recorded,
        complete=True,
        other_failures=frozenset(),
        named={},
    )
    plan = ReparsePlan(env=cast(Any, None), past=past, transport=cast(Any, None))
    lost = plan.lost()
    assert len(lost) == MAX_NAMED + 3
    assert all(ref.url is None and ref.native_id == ref.expression_native_id for ref in lost)
    assert (plan.not_rediscovered, len(plan.not_rediscovered_named)) == (MAX_NAMED + 3, MAX_NAMED)


# --- run N's staged rows deleted by the retention ---------------------------------------- #


@pytest.mark.parametrize(
    "gone",
    [set(), {"A@2026-01-01"}, {"A@2026-01-01", "C@2026-01-01"}],
    ids=["none", "half", "all"],
)
async def test_in_key_mode_however_many_staged_rows_are_left_run_n_s_documents_stay_out(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    break_parser: BreakParser,
    no_network: NoNetwork,
    gone: set[str],
) -> None:
    # The retention deletes a run's staged rows in batches, so a re-parse may start with
    # some, all or none of run N's rows gone: the documents it selects are the same.
    past = await _past_run(run_env, toy, toy_api, break_parser)
    await _set_stats(run_env, past, failed_snapshots=[])  # selection by elimination
    async with run_env.session_factory.begin() as session:
        await session.execute(
            delete(StagedItem).where(
                StagedItem.run_id == past, StagedItem.expression_native_id.in_(gone)
            )
        )
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past)

    assert (outcome.run.discovered, outcome.run.parsed, outcome.run.failed) == (1, 1, 0)
    reparse = outcome.reparse["reparse"]
    assert reparse["selection"] == "key"
    assert reparse["skipped_staged_by_run"] == 2 - len(gone)
    assert reparse["skipped_published_by_run"] == len(gone)
    assert (reparse["new_versions"], reparse["already_published"]) == (0, 0)
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason
    async with run_env.session_factory() as session:
        published = (
            await session.scalars(select(Expression.native_id).order_by(Expression.native_id))
        ).all()
    assert published == ["A@2026-01-01", B_VERSION, "C@2026-01-01"]


async def test_in_key_mode_another_run_s_files_and_expressions_are_not_run_n_s_own(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    break_parser: BreakParser,
    no_network: NoNetwork,
) -> None:
    # A first run publishes A, B and C; run N fetches the same bytes and fails on B. Once
    # run N's rows are gone and its expressions carry another run's id (a later run's
    # re-tag, set by hand here), neither signal names A or C as run N's own: their files
    # predate run N. They go through the published check, and so does B (recorded, with
    # the bytes already published). The toy source pairs by recorded hash only.
    for name in ("A", "B", "C"):
        toy_api.add(name, version=f"{name}@2026-01-01")
    first = await run_pipeline(run_env, toy, kind=RunKind.BACKFILL, window=WINDOW, route="all")
    break_parser({"B"})
    past = await run_pipeline(
        run_env,
        toy,
        kind=RunKind.BACKFILL,
        window=WINDOW,
        route="all",
        verdicts=DefaultVerdictProvider(),
    )
    break_parser(set())
    await _set_stats(run_env, past.run.run_id, failed_snapshots=[])
    async with run_env.session_factory.begin() as session:
        await session.execute(delete(StagedItem).where(StagedItem.run_id == past.run.run_id))
        await session.execute(update(Expression).values(run_id=first.run.run_id))
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past.run.run_id)

    reparse = outcome.reparse["reparse"]
    assert (reparse["skipped_staged_by_run"], reparse["skipped_published_by_run"]) == (0, 0)
    assert (reparse["already_published"], reparse["new_versions"]) == (3, 0)
    assert outcome.run.discovered == 0


@pytest.mark.parametrize("bound", ["started_at", "finished_at"])
async def test_run_n_s_window_is_closed_at_both_ends(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    break_parser: BreakParser,
    no_network: NoNetwork,
    bound: str,
) -> None:
    # A file first stored exactly at run N's start or finish is its own; one a moment
    # outside (an earlier or a later run's) is not. run_id is cleared so only the file's
    # time decides.
    past = await _past_run(run_env, toy, toy_api, break_parser)
    await _set_stats(run_env, past, failed_snapshots=[])
    run = await _run(run_env, past)
    edge = getattr(run, bound)
    outside = (
        edge - timedelta(microseconds=1)
        if bound == "started_at"
        else edge + timedelta(microseconds=1)
    )
    async with run_env.session_factory.begin() as session:
        await session.execute(delete(StagedItem).where(StagedItem.run_id == past))
        await session.execute(update(Expression).values(run_id=None))
        for version, stored_at in (("A@2026-01-01", edge), ("C@2026-01-01", outside)):
            sha256 = await session.scalar(
                select(Expression.raw_sha256).where(Expression.native_id == version)
            )
            await session.execute(
                update(RawSnapshotRow)
                .where(RawSnapshotRow.sha256 == sha256)
                .values(created_at=stored_at)
            )
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past)

    reparse = outcome.reparse["reparse"]
    assert reparse["skipped_published_by_run"] == 1  # A, stored at the edge
    assert reparse["already_published"] == 1  # C, through the published check
    assert (outcome.run.discovered, outcome.run.parsed) == (1, 1)  # B


async def test_a_run_that_did_not_publish_and_lost_staged_rows_is_refused_by_elimination(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    break_parser: BreakParser,
) -> None:
    # A blocked or never-judged run's good documents were never published: by
    # elimination only its staged rows keep them out. With rows gone it is refused.
    for name in ("A", "B", "C"):
        toy_api.add(name, version=f"{name}@2026-01-01")
    break_parser({"B"})
    past = await run_pipeline(run_env, toy, kind=RunKind.BACKFILL, window=WINDOW, route="all")
    assert past.publish.verdict is RunVerdict.QUARANTINED
    break_parser(set())
    run_id = past.run.run_id
    await _set_stats(run_env, run_id, failed_snapshots=[])
    async with run_env.session_factory.begin() as session:
        await session.execute(
            delete(StagedItem).where(
                StagedItem.run_id == run_id, StagedItem.expression_native_id == "A@2026-01-01"
            )
        )
        await session.execute(update(Run).where(Run.id == run_id).values(verdict=None))

    await _refused(run_env, toy, run_id, "kept 1 of its 2 staged documents")

    # with a complete failed_snapshots it selects exactly the recorded failures: allowed
    run = await _run(run_env, run_id)
    recorded = [[B_VERSION, run.stats["failed_documents"][0]["raw_sha256"]]]
    await _set_stats(run_env, run_id, failed_snapshots=recorded)
    assert (await load_past_run(run_env, toy, run_id)).complete


async def test_the_hint_for_a_run_of_named_works_runs_as_it_stands(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", break_parser: BreakParser
) -> None:
    past = await _past_run(run_env, toy, toy_api, break_parser)
    async with run_env.session_factory.begin() as session:
        run = await session.get_one(Run, past)
        run.stats = {**run.stats, "works": ["W1"]}
    with pytest.raises(ReparseRefusedError) as refused:
        await reparse_run(run_env, toy, past)
    [command] = re.findall(r"`(lawc [^`]+)`", str(refused.value))
    args = cli._parser().parse_args(shlex.split(command)[1:])
    assert (args.command, args.source, args.works) == ("backfill", "toy_source", ["ID"])

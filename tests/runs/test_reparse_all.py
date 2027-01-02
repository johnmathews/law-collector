"""`reparse_run(..., all_documents=True)` (W41, `lawc reparse --all`): every document of a
quarantined backfill, re-read from storage into a new run.

On a private Postgres database with the toy source. Run N is a backfill the real health
rules quarantine: the toy parser is patched to fail on B (1 of 3), as a parser bug would,
and then fixed. Its good documents A and C wait in `staged_item`. The re-parse runs with
a "network" that fails on any call, and with httpx's real network transport made to fail
too: A and C come back from their staged rows and the blob store, B from the replayed
discovery and the file run N recorded.
"""

import hashlib
import json
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

import httpx2
import pytest
from sqlalchemy import delete, func, insert, select, update

from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.base import DocRef, ParseError, RawSnapshot, WebPageError
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Expression, FetchState, Run, RunKind, RunStatus, RunVerdict
from lawc.db.models import RawSnapshot as RawSnapshotRow
from lawc.db.models.core import ChangeEvent, ExpressionProvision, ProvisionVersion
from lawc.db.models.staging import StagedItem, StagedItemKind
from lawc.fetch import ManualClock
from lawc.fetch.result import Integrity, IntegrityMismatch
from lawc.pipeline import run_pipeline
from lawc.runs import reparse
from lawc.runs.reparse import (
    SNAPSHOT_MISSING,
    PastRun,
    ReparsePlan,
    ReparseRefusedError,
    _integrity,
    reparse_run,
)
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.runs.conftest import NoNetwork, ToyApi

WINDOW = (date(2026, 1, 1), date(2026, 1, 31))
HOST = "toy.example.test"
FEED = f"https://{HOST}/all?from=2026-01-01&to=2026-01-31"
META = f"https://{HOST}/meta/{{}}.json"
A, B, C = "A@2026-01-01", "B@2026-01-01", "C@2026-01-01"


@pytest.fixture(autouse=True)
def nothing_leaves(real_network: list[httpx2.Request]) -> Iterator[None]:
    """Every test here: no request reached httpx's real network transport."""
    yield
    assert real_network == [], [str(request.url) for request in real_network]


@pytest.fixture
def broken(toy: RegisteredSource, monkeypatch: pytest.MonkeyPatch) -> Iterator[set[str]]:
    """Ids the toy parser fails on (a parser bug); clear the set to fix it."""
    real = toy.collector_class.parse
    ids: set[str] = set()

    def parse(self: Any, raw: RawSnapshot) -> Any:
        if raw.ref.native_id in ids:
            msg = f"a parser bug on {raw.ref.native_id}"
            raise ParseError(msg)
        return real(self, raw)

    monkeypatch.setattr(toy.collector_class, "parse", parse)
    yield ids


async def _quarantined_run(
    env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", broken: set[str], **item: Any
) -> int:
    """Run N: a backfill of A, B and C that fails to parse B, quarantined by the health
    rules (1 of 3 failed); A and C stay staged. The parser is fixed afterwards."""
    for name in ("A", "B", "C"):
        toy_api.add(name, version=f"{name}@2026-01-01", **item)
    broken.add("B")
    outcome = await run_pipeline(env, toy, kind=RunKind.BACKFILL, window=WINDOW, route="all")
    assert (outcome.run.parsed, outcome.run.failed) == (2, 1)
    assert outcome.publish.verdict is RunVerdict.QUARANTINED, outcome.publish.reason
    broken.clear()
    return outcome.run.run_id


async def _run(env: RunEnvironment, run_id: int) -> Run:
    async with env.session_factory() as session:
        run = await session.get(Run, run_id)
    assert run is not None
    return run


async def _count(env: RunEnvironment, model: Any) -> int:
    async with env.session_factory() as session:
        return int(await session.scalar(select(func.count()).select_from(model)) or 0)


async def _set(env: RunEnvironment, run_id: int, **values: Any) -> None:
    async with env.session_factory.begin() as session:
        await session.execute(update(Run).where(Run.id == run_id).values(**values))


async def _published(env: RunEnvironment) -> dict[str, Expression]:
    async with env.session_factory() as session:
        rows = (await session.scalars(select(Expression))).all()
    return {row.native_id or "": row for row in rows}


async def _staged_retrieved_at(env: RunEnvironment, run_id: int) -> dict[str, datetime]:
    async with env.session_factory() as session:
        rows = await session.execute(
            select(StagedItem.expression_native_id, StagedItem.document).where(
                StagedItem.run_id == run_id, StagedItem.kind == StagedItemKind.DOCUMENT
            )
        )
        return {
            expression or "": datetime.fromisoformat(document["expression"]["retrieved_at"])
            for expression, document in rows
        }


async def _texts(env: RunEnvironment, version: str) -> list[str]:
    async with env.session_factory() as session:
        rows = await session.scalars(
            select(ProvisionVersion.text)
            .join(
                ExpressionProvision,
                ExpressionProvision.provision_version_id == ProvisionVersion.id,
            )
            .join(Expression, Expression.id == ExpressionProvision.expression_id)
            .where(Expression.native_id == version)
        )
        return list(rows)


# --- the re-read ------------------------------------------------------------------------ #


async def test_all_rereads_staged_documents_and_failures_and_publishes_with_no_request(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    broken: set[str],
    no_network: "NoNetwork",
    blobstore: InMemoryBlobStore,
    monkeypatch: pytest.MonkeyPatch,
    real_network: list[httpx2.Request],
) -> None:
    past = await _quarantined_run(run_env, toy, toy_api, broken)
    monkeypatch.setattr(reparse, "STAGED_BATCH", 1)  # one staged row a query: keyset paging
    snapshots, writes = await _count(run_env, RawSnapshotRow), blobstore.writes
    staged_at = await _staged_retrieved_at(run_env, past)
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past, all_documents=True)

    assert real_network == []  # nothing left the process (NoNetwork is never called)
    run = outcome.run
    assert (run.kind, run.status, run.window) == (RunKind.BACKFILL, "succeeded", WINDOW)
    assert (run.discovered, run.fetched, run.parsed, run.failed) == (3, 3, 3, 0)
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason
    assert outcome.publish.changes.new_works == 3
    stats = (await _run(run_env, run.run_id)).stats
    assert stats["reparse_of"] == past
    assert stats["reparse"] == {
        "of_run": past,
        "selection": "all",
        "by_recorded_hash": 1,
        "by_key": 0,
        "missing": 0,
        "ambiguous": 0,
        "unpaired": [],
        "new_versions": 0,
        "already_published": 0,
        "skipped_not_failed": 2,  # A and C, rediscovered: read from staging already
        "skipped_staged_by_run": 0,
        "skipped_published_by_run": 0,
        "skipped_other_failures": 0,
        "withdrawals_skipped": 0,
        "candidates": None,
        "keyless_candidates": 0,
        "not_rediscovered": {"count": 0, "expressions": []},
        "discovery_served": 1,
        "discovery_newer_than_run": {"count": 0, "urls": []},
        "from_staged": 2,
        "staged_missing": 0,
        "carried_failures": {"count": 0, "stages": {}, "documents": []},
        "failures_already_staged": 0,
        "companion_served": 0,
        "companion_newer_than_run": {"count": 0, "urls": []},
    }
    published = await _published(run_env)
    assert sorted(published) == [A, B, C]
    assert {row.run_id for row in published.values()} == {run.run_id}
    # retrieved_at is never "now": run N's staged time, and B's raw file's stored time
    assert published[A].retrieved_at == staged_at[A]
    assert published[C].retrieved_at == staged_at[C]
    async with run_env.session_factory() as session:
        stored = await session.get(RawSnapshotRow, published[B].raw_sha256)
    assert stored is not None and published[B].retrieved_at == stored.created_at
    # run N itself is untouched: still quarantined, its rows still there
    assert (await _run(run_env, past)).verdict is RunVerdict.QUARANTINED
    # nothing about the source changed
    assert await _count(run_env, RawSnapshotRow) == snapshots
    assert blobstore.writes == writes


async def test_reading_a_whole_run_again_publishes_no_more_than_the_first_batch(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    broken: set[str],
    batch_of_two: str,
) -> None:
    past = await _quarantined_run(run_env, toy, toy_api, broken)
    outcome = await reparse_run(run_env, toy, past, all_documents=True)
    assert outcome.publish.verdict is RunVerdict.HELD
    assert outcome.publish.reason.startswith(batch_of_two)


async def test_the_staged_path_survives_an_overwritten_fetch_state(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    broken: set[str],
    no_network: "NoNetwork",
) -> None:
    past = await _quarantined_run(run_env, toy, toy_api, broken)
    docs = f"https://{HOST}/docs/{{}}.json"
    async with run_env.session_factory.begin() as session:
        b_sha = await session.scalar(
            select(FetchState.raw_sha256).where(FetchState.url == docs.format("B"))
        )
        # a later run fetched A and C again: A's row is gone, C's names another file
        await session.execute(delete(FetchState).where(FetchState.url == docs.format("A")))
        await session.execute(
            update(FetchState).where(FetchState.url == docs.format("C")).values(raw_sha256=b_sha)
        )
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past, all_documents=True)

    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason
    async with run_env.session_factory() as session:
        staged = dict(
            (
                await session.execute(
                    select(StagedItem.expression_native_id, StagedItem.raw_sha256).where(
                        StagedItem.run_id == past
                    )
                )
            ).all()
        )
    published = await _published(run_env)
    assert published[A].raw_sha256 == staged[A]
    assert published[C].raw_sha256 == staged[C]
    assert await _texts(run_env, C) == ["Tekst."]


async def test_a_run_without_parse_failures_is_reread_without_a_replay(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    no_network: "NoNetwork",
) -> None:
    # Run N declares only toy-1, and B is a toy-2 file: drift quarantines it, with no
    # parse failure. The fix is the source.toml entry, not a parser change.
    narrow = replace(toy, config=toy.config.model_copy(update={"schema_versions": ["toy-1"]}))
    toy_api.add("A", version=A)
    toy_api.add("B", toy_api.document("B", schema="toy-2"), version=B)
    first = await run_pipeline(run_env, narrow, kind=RunKind.BACKFILL, window=WINDOW, route="all")
    assert first.publish.verdict is RunVerdict.QUARANTINED, first.publish.reason
    assert first.run.failed == 0
    past = first.run.run_id
    async with run_env.session_factory.begin() as session:
        await session.execute(delete(FetchState))  # no replay: fetch_state is not needed
    run_env.transport = no_network

    with pytest.raises(ReparseRefusedError, match="has no parse failures"):
        await reparse_run(run_env, toy, past)  # without --all: nothing to re-parse
    outcome = await reparse_run(run_env, toy, past, all_documents=True)

    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason
    assert (outcome.run.discovered, outcome.run.parsed, outcome.run.withdrawn) == (2, 2, 0)
    stats = outcome.reparse["reparse"]
    assert stats["from_staged"] == 2
    assert (stats["discovery_served"], stats["withdrawals_skipped"]) == (0, 0)
    assert stats["skipped_not_failed"] == 0
    assert stats["carried_failures"] == {"count": 0, "stages": {}, "documents": []}
    assert sorted(await _published(run_env)) == [A, B]


# --- run N's other failures, carried ------------------------------------------------- #


NARROW_SCHEMAS = ["toy-1"]


async def _drift_run(
    env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", good: int
) -> int:
    """Run N: `good` documents, the first a toy-2 file while run N declares toy-1 only,
    so drift quarantines it, plus whatever failing items the test added. Pacing and
    retries run on a manual clock."""
    narrow = replace(toy, config=toy.config.model_copy(update={"schema_versions": NARROW_SCHEMAS}))
    for number in range(good):
        name = f"G{number}"
        body = toy_api.document(name, schema="toy-2" if number == 0 else "toy-1")
        toy_api.add(name, body, version=f"{name}@2026-01-01")
    env.clock = ManualClock()
    outcome = await run_pipeline(env, narrow, kind=RunKind.BACKFILL, window=WINDOW, route="all")
    assert outcome.publish.verdict is RunVerdict.QUARANTINED, outcome.publish.reason
    assert outcome.run.failed == sum(
        (await _run(env, outcome.run.run_id)).stats["failures"].values()
    )
    return outcome.run.run_id


async def test_fetch_failures_are_carried_and_keep_the_run_quarantined(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    no_network: "NoNetwork",
) -> None:
    # Run N could not fetch 2 of 5 documents (40%, limit 20%). Without carrying them,
    # --all would see 3 of 3 fetched and publish a window with two documents missing.
    for name in ("A", "B", "C", "X", "Y"):
        toy_api.add(name, version=f"{name}@2026-01-01")
    toy_api.statuses.update({"X": 404, "Y": 404})
    first = await run_pipeline(run_env, toy, kind=RunKind.BACKFILL, window=WINDOW, route="all")
    assert first.publish.verdict is RunVerdict.QUARANTINED, first.publish.reason
    assert "2 of 5 documents could not be fetched" in first.publish.reason
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, first.run.run_id, all_documents=True)

    assert outcome.publish.verdict is RunVerdict.QUARANTINED, outcome.publish.reason
    assert "2 of 5 documents could not be fetched" in outcome.publish.reason
    assert (outcome.run.fetched, outcome.run.parsed, outcome.run.failed) == (3, 3, 2)
    stats = (await _run(run_env, outcome.run.run_id)).stats
    assert stats["failures"] == {"fetch": 2}
    assert stats["reparse"]["carried_failures"] == {
        "count": 2,
        "stages": {"fetch": 2},
        "documents": ["X", "Y"],
    }
    assert stats["reparse"]["discovery_served"] == 0  # no parse failures: no replay
    named = {item["native_id"]: item for item in stats["failed_documents"]}
    assert named["X"]["stage"] == "fetch"
    assert f"carried from run {first.run.run_id}" in named["X"]["reason"]
    assert await _published(run_env) == {}


async def test_a_page_that_a_reader_refused_is_read_again_and_one_never_stored_is_carried(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    no_network: "NoNetwork",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reader took B's new format for a web page. Its file is stored; C's page is not."""
    for name in ("A", "B", "C"):
        toy_api.add(name, version=f"{name}@2026-01-01")
    toy_api.documents["C"] = b"<html><title>Back soon</title></html>"
    real = toy.collector_class.parse

    def parse(self: Any, raw: RawSnapshot) -> Any:
        if raw.ref.native_id == "B":
            msg = "no mark of a document"
            raise WebPageError(msg)
        return real(self, raw)

    with monkeypatch.context() as patched:
        patched.setattr(toy.collector_class, "parse", parse)
        first = await run_pipeline(run_env, toy, kind=RunKind.BACKFILL, window=WINDOW, route="all")
    assert (await _run(run_env, first.run.run_id)).stats["failures"] == {"web_page": 2}
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, first.run.run_id, all_documents=True)
    stats = (await _run(run_env, outcome.run.run_id)).stats
    assert (outcome.run.parsed, stats["failures"]) == (2, {"web_page": 1})
    assert stats["reparse"]["carried_failures"]["documents"] == ["C"]

    alone = await reparse_run(run_env, toy, first.run.run_id)
    assert (alone.run.parsed, alone.run.failed) == (1, 0)


async def test_transient_fetch_failures_under_the_limit_are_carried_as_a_fresh_backfill_counts(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    no_network: "NoNetwork",
) -> None:
    toy_api.add("Z", version="Z@2026-01-01")
    toy_api.statuses["Z"] = 503  # a server error on every try: a fetch failure
    past = await _drift_run(run_env, toy, toy_api, good=8)  # 1 of 9 failed: 11%, limit 20%
    network = run_env.transport
    run_env.transport = no_network

    reread = await reparse_run(run_env, toy, past, all_documents=True)

    reparse_stats = (await _run(run_env, reread.run.run_id)).stats
    assert reparse_stats["reparse"]["carried_failures"] == {
        "count": 1,
        "stages": {"fetch": 1},
        "documents": ["Z"],
    }
    # a fresh backfill of the window, with today's source.toml, counts the same
    run_env.transport = network
    fresh = await run_pipeline(run_env, toy, kind=RunKind.BACKFILL, window=WINDOW, route="all")
    fresh_stats = (await _run(run_env, fresh.run.run_id)).stats
    assert reread.publish.verdict is fresh.publish.verdict is RunVerdict.PUBLISHABLE
    assert reparse_stats["failures"] == fresh_stats["failures"] == {"fetch": 1}
    assert (reread.run.fetched, reread.run.failed) == (fresh.run.fetched, fresh.run.failed)


async def test_an_integrity_failure_is_carried(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    no_network: "NoNetwork",
) -> None:
    toy_api.add("H", version="H@2026-01-01", sha256="0" * 64)  # a declared hash it fails
    past = await _drift_run(run_env, toy, toy_api, good=6)  # 1 of 7: under the fetch limit
    assert (await _run(run_env, past)).stats["failures"] == {"hash_mismatch": 1}
    network = run_env.transport
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past, all_documents=True)

    stats = (await _run(run_env, outcome.run.run_id)).stats
    assert stats["failures"] == {"hash_mismatch": 1}
    assert stats["reparse"]["carried_failures"]["stages"] == {"hash_mismatch": 1}
    [failed] = stats["failed_documents"]
    assert (failed["native_id"], failed["stage"]) == ("H", "hash_mismatch")
    assert (outcome.run.fetched, outcome.run.failed) == (6, 1)
    # integrity failures only clear the transient flag: 1 of 7 under the fetch limit
    # publishes, as a fresh backfill of the window does
    run_env.transport = network
    fresh = await run_pipeline(run_env, toy, kind=RunKind.BACKFILL, window=WINDOW, route="all")
    assert (await _run(run_env, fresh.run.run_id)).stats["failures"] == {"hash_mismatch": 1}
    assert outcome.publish.verdict is fresh.publish.verdict is RunVerdict.PUBLISHABLE


async def test_two_failures_of_one_expression_at_different_urls_stay_two(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    no_network: "NoNetwork",
) -> None:
    # Run N failed one expression at two URLs: 2 of 9 fetches (22%, over the 20% limit).
    # Collapsed into one, the re-read would see 1 of 8 (12.5%) and publish.
    past = await _drift_run(run_env, toy, toy_api, good=7)
    run = await _run(run_env, past)
    failed = [
        {
            "native_id": "D",
            "expression_native_id": "D@2026-01-01",
            "url": f"https://toy.example/{path}/D",
            "stage": "fetch",
            "reason": "HTTP 404",
        }
        for path in ("docs", "mirror")
    ]
    stats = {**run.stats, "failures": {"fetch": 2}, "failed_documents": failed}
    await _set(run_env, past, stats=stats)
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past, all_documents=True)

    reread = (await _run(run_env, outcome.run.run_id)).stats
    assert reread["failures"] == {"fetch": 2}
    assert reread["reparse"]["carried_failures"] == {
        "count": 2,
        "stages": {"fetch": 2},
        "documents": ["D", "D"],
    }
    assert sorted(item["url"] for item in reread["failed_documents"]) == [
        entry["url"] for entry in failed
    ]
    assert (outcome.run.fetched, outcome.run.failed) == (7, 2)
    assert outcome.publish.verdict is RunVerdict.QUARANTINED, outcome.publish.reason
    assert "fetch" in (outcome.publish.reason or "")


def test_failures_past_the_named_fifty_are_carried_with_a_placeholder() -> None:
    past = PastRun(
        id=7,
        source_id=1,
        started_at=datetime(2026, 1, 1, tzinfo=UTC),
        finished_at=datetime(2026, 1, 2, tzinfo=UTC),
        route=None,
        window=WINDOW,
        parse_failures=0,
        recorded={},
        complete=True,
        other_failures=frozenset(),
        named={},
        all_documents=True,
        carried={"fetch": 3, "host_not_allowed": 1},
        carried_named=(
            {"native_id": "X", "expression_native_id": "X@1", "stage": "fetch", "reason": "404"},
        ),
    )
    plan = ReparsePlan(env=cast(Any, None), past=past, transport=cast(Any, None))

    refs = plan.carried()

    assert [ref.native_id for ref in refs] == [
        "X",
        "run-7-fetch-2",
        "run-7-fetch-3",
        "run-7-host_not_allowed-1",
    ]
    assert all(ref.url is None for ref in refs)
    assert [plan.carried_failure(ref).stage for ref in refs] == [
        "fetch",
        "fetch",
        "fetch",
        "host_not_allowed",
    ]

    assert "404" in str(plan.carried_failure(refs[0]))
    assert "not named" in str(plan.carried_failure(refs[1]))
    assert plan.carried_counts == {"fetch": 3, "host_not_allowed": 1}


def test_named_failures_failed_documents_cannot_tell_apart_are_both_carried() -> None:
    # Run N's keys differed in what `failed_documents` does not record (the language):
    # the second becomes a placeholder rather than being dropped.
    entry = {
        "native_id": "X",
        "expression_native_id": "X@1",
        "url": "https://toy.example/docs/X",
        "stage": "fetch",
        "reason": "404",
    }
    past = PastRun(
        id=7,
        source_id=1,
        started_at=datetime(2026, 1, 1, tzinfo=UTC),
        finished_at=datetime(2026, 1, 2, tzinfo=UTC),
        route=None,
        window=WINDOW,
        parse_failures=0,
        recorded={},
        complete=True,
        other_failures=frozenset(),
        named={},
        all_documents=True,
        carried={"fetch": 2},
        carried_named=(entry, dict(entry)),
    )
    plan = ReparsePlan(env=cast(Any, None), past=past, transport=cast(Any, None))

    refs = plan.carried()

    assert [(ref.native_id, ref.url) for ref in refs] == [
        ("X", "https://toy.example/docs/X"),
        ("run-7-fetch-2", None),
    ]
    assert plan.carried_counts == {"fetch": 2}
    assert "carried as run-7-fetch-2" in str(plan.carried_failure(refs[1]))


async def test_a_newer_version_published_by_a_later_run_comes_out_stale(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    broken: set[str],
    no_network: "NoNetwork",
) -> None:
    past = await _quarantined_run(run_env, toy, toy_api, broken)
    toy_api.documents["A"] = toy_api.document("A", text="Nieuwere tekst.")
    later = await run_pipeline(run_env, toy, kind=RunKind.BACKFILL, window=WINDOW, route="all")
    assert later.publish.verdict is RunVerdict.PUBLISHABLE, later.publish.reason
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past, all_documents=True)

    # A and C were retrieved by run N, before the later run: older copies, skipped. B is
    # published with the very file run N recorded.
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason
    assert outcome.publish.changes.stale == 2
    assert outcome.publish.changes.changed == 0
    assert outcome.reparse["reparse"]["already_published"] == 1
    assert await _texts(run_env, A) == ["Nieuwere tekst."]
    published = await _published(run_env)
    assert published[A].run_id == later.run.run_id


async def test_a_second_all_after_the_first_published_changes_nothing(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    broken: set[str],
    no_network: "NoNetwork",
) -> None:
    past = await _quarantined_run(run_env, toy, toy_api, broken)
    run_env.transport = no_network
    first = await reparse_run(run_env, toy, past, all_documents=True)
    assert first.publish.verdict is RunVerdict.PUBLISHABLE, first.publish.reason
    assert first.publish.events > 0
    events = await _count(run_env, ChangeEvent)

    second = await reparse_run(run_env, toy, past, all_documents=True)

    # A and C: the same bytes and the same retrieved_at as published, so unchanged; B:
    # the recorded file is the published one, so it is not taken again
    assert second.publish.verdict is RunVerdict.PUBLISHABLE, second.publish.reason
    changes = second.publish.changes
    assert changes.unchanged == second.run.parsed == 2
    assert (changes.new_works, changes.new_expressions, changes.changed) == (0, 0, 0)
    assert (changes.corrections, changes.metadata_updates, changes.stale) == (0, 0, 0)
    assert second.reparse["reparse"]["already_published"] == 1
    assert second.publish.events == 0
    assert await _count(run_env, ChangeEvent) == events


async def test_the_staged_integrity_record_is_kept(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    broken: set[str],
    no_network: "NoNetwork",
) -> None:
    # A source that declares digests (as eu_cellar does): run N's documents are verified,
    # and the staged documents record it. The re-read keeps that record.
    for name in ("A", "B", "C"):
        body = toy_api.document(name)
        toy_api.add(
            name, body, version=f"{name}@2026-01-01", sha256=hashlib.sha256(body).hexdigest()
        )
    broken.add("B")
    first = await run_pipeline(run_env, toy, kind=RunKind.BACKFILL, window=WINDOW, route="all")
    assert first.publish.verdict is RunVerdict.QUARANTINED
    broken.clear()
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, first.run.run_id, all_documents=True)

    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason
    published = await _published(run_env)
    for version in (A, C):  # from staging
        assert published[version].source_metadata["integrity"] == {"status": "verified"}
    assert outcome.publish.changes.metadata_updates == 0


@pytest.mark.parametrize(
    "record",
    [
        None,
        {"status": "verified"},
        {
            "status": "unverified",
            "algorithm": "sha256",
            "declared_hash": "a" * 64,
            "served_hash": "b" * 64,
            "declared_size": 10,
            "served_size": 12,
            "source_last_modified": "Tue, 01 Dec 2026 10:00:00 GMT",
        },
        {
            "status": "unverified",
            "algorithm": "sha512",
            "declared_hash": "c",
            "served_hash": "d",
            "declared_size": 1,
            "served_size": 2,
            "source_last_modified": None,
        },
    ],
)
def test_an_integrity_record_round_trips(record: dict[str, Any] | None) -> None:
    integrity, mismatch, modified = _integrity(record)
    raw = RawSnapshot.from_bytes(
        DocRef(native_id="X", url="https://x.test/x"),
        b"x",
        source_url="https://x.test/x",
        retrieved_at=datetime(2026, 1, 1, tzinfo=UTC),
        integrity=integrity,
        mismatch=mismatch,
        source_last_modified=modified,
    )
    assert raw.integrity_record() == record
    if record and record["status"] == "unverified":
        assert isinstance(mismatch, IntegrityMismatch) and integrity is Integrity.UNVERIFIED


async def test_a_staged_file_missing_from_storage_is_a_counted_failure(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    broken: set[str],
    no_network: "NoNetwork",
    blobstore: InMemoryBlobStore,
) -> None:
    past = await _quarantined_run(run_env, toy, toy_api, broken)
    async with run_env.session_factory() as session:
        sha = await session.scalar(
            select(StagedItem.raw_sha256).where(
                StagedItem.run_id == past, StagedItem.expression_native_id == A
            )
        )
    assert sha is not None
    del blobstore._objects[blobstore.key_for(sha)]
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past, all_documents=True)

    assert outcome.reparse["reparse"]["staged_missing"] == 1
    assert outcome.reparse["reparse"]["from_staged"] == 1
    stats = (await _run(run_env, outcome.run.run_id)).stats
    assert stats["failures"] == {SNAPSHOT_MISSING: 1}
    [failed] = stats["failed_documents"]
    assert failed["expression_native_id"] == A and sha in failed["reason"]
    assert outcome.publish.verdict is RunVerdict.QUARANTINED  # 1 of 3 could not be had


def test_a_recorded_failure_already_read_from_staging_is_not_taken_again() -> None:
    past = PastRun(
        id=7,
        source_id=1,
        started_at=datetime(2026, 1, 1, tzinfo=UTC),
        finished_at=datetime(2026, 1, 2, tzinfo=UTC),
        route=None,
        window=WINDOW,
        parse_failures=1,
        recorded={B: frozenset({"a" * 64})},
        complete=True,
        other_failures=frozenset(),
        named={},
        all_documents=True,
    )
    plan = ReparsePlan(env=cast(Any, None), past=past, transport=cast(Any, None))
    plan._staged_expressions.add(B)
    ref = DocRef(native_id="B", url=f"https://{HOST}/docs/B.json", expression_native_id=B)
    assert plan.wanted(ref) is False
    assert plan.failures_already_staged == 1
    assert plan.lost() == []  # accounted for, not lost
    assert plan.selection == "all"


def test_a_staged_failure_the_replay_does_not_rediscover_is_not_lost() -> None:
    # The replay missed B (its day page was overwritten since run N), but --all read B
    # from run N's staging already: it is no fetch failure.
    past = PastRun(
        id=7,
        source_id=1,
        started_at=datetime(2026, 1, 1, tzinfo=UTC),
        finished_at=datetime(2026, 1, 2, tzinfo=UTC),
        route=None,
        window=WINDOW,
        parse_failures=2,
        recorded={B: frozenset({"a" * 64}), C: frozenset({"b" * 64})},
        complete=True,
        other_failures=frozenset(),
        named={},
        all_documents=True,
    )
    plan = ReparsePlan(env=cast(Any, None), past=past, transport=cast(Any, None))
    plan._staged_expressions.add(B)  # and no wanted() call for B

    lost = plan.lost()

    assert [ref.expression_native_id for ref in lost] == [C]  # C was not staged: lost
    assert plan.not_rediscovered == 1
    assert plan.failures_already_staged == 1
    assert plan.lost() == []  # once


async def test_a_staged_failure_missing_from_the_replay_does_not_quarantine(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    broken: set[str],
    no_network: "NoNetwork",
) -> None:
    # End to end: run N recorded a parse failure for C's expression, though it staged C
    # (by hand here; a second reference to one expression could do it), and the stored
    # feed no longer lists C.
    past = await _quarantined_run(run_env, toy, toy_api, broken)
    run = await _run(run_env, past)
    [[b_version, b_sha]] = run.stats["failed_snapshots"]
    await _set(
        run_env,
        past,
        stats={
            **run.stats,
            "failures": {"parse": 2},
            "failed_snapshots": [[b_version, b_sha], [C, b_sha]],
        },
    )
    toy_api.items = [item for item in toy_api.items if item["id"] != "C"]
    await _store_newer(
        run_env,
        cast(InMemoryBlobStore, run_env.blobstore),
        FEED,
        json.dumps({"items": toy_api.items}).encode(),
    )
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past, all_documents=True)

    stats = outcome.reparse["reparse"]
    assert stats["not_rediscovered"] == {"count": 0, "expressions": []}
    assert stats["failures_already_staged"] == 1
    assert (outcome.run.parsed, outcome.run.failed) == (3, 0)
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason


# --- a collector whose fetch reads a companion URL (nl_op's metadata.xml) ---------------- #


@pytest.fixture
def companion(
    toy: RegisteredSource, toy_api: "ToyApi", monkeypatch: pytest.MonkeyPatch
) -> dict[str, Any]:
    """The toy collector made like nl_op: `fetch` also reads `/meta/<id>.json` into
    `hints["meta"]`, and `parse` needs it (it takes the title from it). `broken` holds
    ids the parser fails on; `meta` the meta records served."""
    real = toy.collector_class.parse
    state: dict[str, Any] = {"broken": set(), "meta": {}}

    async def fetch(self: Any, ref: DocRef) -> RawSnapshot:
        raw: RawSnapshot = await self.http.snapshot(ref)
        fetched = await self.http.get(META.format(ref.native_id))
        meta = json.loads(fetched.require_body())
        return replace(raw, ref=ref.model_copy(update={"hints": {**ref.hints, "meta": meta}}))

    def parse(self: Any, raw: RawSnapshot) -> Any:
        meta = raw.ref.hints.get("meta")
        if not isinstance(meta, dict):
            msg = "the reference carries no meta record"
            raise ParseError(msg)
        if raw.ref.native_id in state["broken"]:
            msg = f"a parser bug on {raw.ref.native_id}"
            raise ParseError(msg)
        document = real(self, raw)
        title = meta["title"]
        expression = document.expression.model_copy(update={"title": title})
        return document.model_copy(update={"expression": expression})

    monkeypatch.setattr(toy.collector_class, "fetch", fetch)
    monkeypatch.setattr(toy.collector_class, "parse", parse)

    async def handle(request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        if path.startswith("/meta/"):
            native_id = path.removeprefix("/meta/").removesuffix(".json")
            return httpx2.Response(200, json=state["meta"][native_id])
        return await toy_api.handle(request)

    state["transport"] = httpx2.MockTransport(handle)
    return state


async def _companion_run(
    env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", companion: dict[str, Any]
) -> int:
    for name in ("A", "B", "C"):
        toy_api.add(name, version=f"{name}@2026-01-01")
        companion["meta"][name] = {"title": f"Titel {name} v1"}
    companion["broken"].add("B")
    env.transport = companion["transport"]
    outcome = await run_pipeline(env, toy, kind=RunKind.BACKFILL, window=WINDOW, route="all")
    assert outcome.publish.verdict is RunVerdict.QUARANTINED, outcome.publish.reason
    companion["broken"].clear()
    return outcome.run.run_id


async def _store_newer(
    env: RunEnvironment, blobstore: InMemoryBlobStore, url: str, body: bytes
) -> None:
    """A later run fetched `url` again, after run N, and got `body`."""
    stored = await blobstore.put(body, content_type="application/json")
    async with env.session_factory.begin() as session:
        await session.execute(
            insert(RawSnapshotRow).values(
                sha256=stored.sha256,
                blob_key=stored.key,
                size_bytes=len(body),
                media_type="application/json",
                created_at=func.now() + timedelta(days=1),
            )
        )
        await session.execute(
            update(FetchState)
            .where(FetchState.url == url)
            .values(raw_sha256=stored.sha256, last_fetched_at=func.now() + timedelta(days=1))
        )


async def test_staged_hints_are_used_as_stored_and_a_failure_fetches_its_companion(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    companion: dict[str, Any],
    no_network: "NoNetwork",
    blobstore: InMemoryBlobStore,
) -> None:
    past = await _companion_run(run_env, toy, toy_api, companion)
    # after run N, both meta records were fetched again with new titles
    for name in ("A", "B"):
        body = json.dumps({"title": f"Titel {name} v2"}).encode()
        await _store_newer(run_env, blobstore, META.format(name), body)
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past, all_documents=True)

    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason
    published = await _published(run_env)
    # A: its staged hints, exactly as run N's fetch left them, not today's fetch_state
    assert published[A].title == "Titel A v1"
    # B: its own fetch, pinned to the recorded file, its companion from fetch_state
    assert published[B].title == "Titel B v2"
    async with run_env.session_factory() as session:
        stored = await session.get(RawSnapshotRow, published[B].raw_sha256)
    assert stored is not None and published[B].retrieved_at == stored.created_at
    stats = outcome.reparse["reparse"]
    assert (stats["from_staged"], stats["by_recorded_hash"]) == (2, 1)
    assert stats["discovery_newer_than_run"] == {"count": 0, "urls": []}
    assert stats["companion_served"] == 1
    assert stats["companion_newer_than_run"] == {"count": 1, "urls": [META.format("B")]}


async def test_a_pinned_failure_whose_newer_version_is_published_comes_out_stale(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    companion: dict[str, Any],
    no_network: "NoNetwork",
) -> None:
    past = await _companion_run(run_env, toy, toy_api, companion)
    # a later run publishes B with new bytes (and A and C, unchanged)
    toy_api.documents["B"] = toy_api.document("B", text="Nieuwere tekst.")
    later = await run_pipeline(run_env, toy, kind=RunKind.BACKFILL, window=WINDOW, route="all")
    assert later.publish.verdict is RunVerdict.PUBLISHABLE, later.publish.reason
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past, all_documents=True)

    stats = outcome.reparse["reparse"]
    # B's recorded file is not the published one, so the replay takes it as a new
    # version and fetches it through the pinned fetch; its retrieved_at is the recorded
    # file's, older than the later run's copy: stale, not published over it
    assert (stats["new_versions"], stats["by_recorded_hash"]) == (1, 1)
    assert stats["companion_served"] == 1
    assert outcome.publish.changes.stale == 3  # B, and A and C from staging
    assert outcome.publish.changes.changed == 0
    assert await _texts(run_env, B) == ["Nieuwere tekst."]
    assert (await _published(run_env))[B].run_id == later.run.run_id


async def test_the_failures_only_reparse_fetches_companions_too(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    companion: dict[str, Any],
    no_network: "NoNetwork",
) -> None:
    # Before W41, a failure was rebuilt from its discovered reference only, without the
    # companion record, and failed at parse again (nl_op: no hints["metadata"]).
    past = await _companion_run(run_env, toy, toy_api, companion)
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past)

    assert (outcome.run.parsed, outcome.run.failed) == (1, 0)
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason
    stats = outcome.reparse["reparse"]
    assert stats["selection"] == "recorded"
    assert (stats["by_recorded_hash"], stats["discovery_served"]) == (1, 1)
    assert stats["companion_served"] == 1
    assert stats["companion_newer_than_run"] == {"count": 0, "urls": []}
    assert "from_staged" not in stats  # --all's own counts only with --all
    assert (await _published(run_env))[B].title == "Titel B v1"


async def test_a_fetch_that_does_not_read_the_recorded_file_is_a_counted_failure(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    companion: dict[str, Any],
    no_network: "NoNetwork",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    past = await _companion_run(run_env, toy, toy_api, companion)

    async def elsewhere(self: Any, ref: DocRef) -> RawSnapshot:
        other = ref.model_copy(update={"url": f"https://{HOST}/docs/C.json"})
        return cast(RawSnapshot, await self.http.snapshot(other))

    monkeypatch.setattr(toy.collector_class, "fetch", elsewhere)
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past)

    stats = (await _run(run_env, outcome.run.run_id)).stats
    assert stats["failures"] == {SNAPSHOT_MISSING: 1}
    assert "not the raw file run" in stats["failed_documents"][0]["reason"]


async def test_a_pinned_failure_whose_file_left_the_blob_store_is_missing(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    companion: dict[str, Any],
    no_network: "NoNetwork",
    blobstore: InMemoryBlobStore,
) -> None:
    past = await _companion_run(run_env, toy, toy_api, companion)
    [[_, sha]] = (await _run(run_env, past)).stats["failed_snapshots"]
    del blobstore._objects[blobstore.key_for(sha)]
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past)

    stats = (await _run(run_env, outcome.run.run_id)).stats
    assert stats["failures"] == {SNAPSHOT_MISSING: 1}
    assert "is not in the blob store" in stats["failed_documents"][0]["reason"]
    assert outcome.reparse["reparse"]["missing"] == 1


# --- refusals -------------------------------------------------------------------------- #


async def _refused(env: RunEnvironment, toy: RegisteredSource, run_id: int, words: str) -> None:
    runs = await _count(env, Run)
    with pytest.raises(ReparseRefusedError, match=words):
        await reparse_run(env, toy, run_id, all_documents=True)
    assert await _count(env, Run) == runs  # nothing written


@pytest.mark.parametrize(
    ("verdict", "words"),
    [
        (RunVerdict.PUBLISHABLE, r"is publishable.*without --all\) re-parses"),
        (RunVerdict.HELD, r"is held for review.*`lawc release \d+`"),
        (RunVerdict.BLOCKED, r"is blocked.*`lawc backfill toy_source --from 2026-01-01"),
        (None, r"has no verdict.*`lawc publish \d+`"),
    ],
)
async def test_all_refuses_a_run_that_is_not_quarantined(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    broken: set[str],
    verdict: RunVerdict | None,
    words: str,
) -> None:
    past = await _quarantined_run(run_env, toy, toy_api, broken)
    await _set(run_env, past, verdict=verdict)
    await _refused(run_env, toy, past, words)


async def test_all_refuses_a_run_that_staged_a_withdrawal(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", broken: set[str]
) -> None:
    toy_api.withdraw("GONE")
    past = await _quarantined_run(run_env, toy, toy_api, broken)
    staged = await _count(run_env, StagedItem)
    await _refused(run_env, toy, past, r"staged 1 withdrawal.*`lawc backfill toy_source --from")
    assert await _count(run_env, StagedItem) == staged  # nothing staged either


async def _insert_run(
    env: RunEnvironment,
    past: int,
    *,
    status: RunStatus = RunStatus.SUCCEEDED,
    verdict: RunVerdict | None = None,
    stats: dict[str, Any] | None = None,
    started_at: datetime | None = None,
) -> int:
    """A run of run N's source, after it (a higher id), as the database would hold it."""
    source_id = (await _run(env, past)).source_id
    finished = None if status is RunStatus.RUNNING else datetime.now(UTC)
    async with env.session_factory.begin() as session:
        later_id = await session.scalar(
            insert(Run)
            .values(
                source_id=source_id,
                kind=RunKind.SCHEDULED,
                status=status,
                finished_at=finished,
                verdict=verdict,
                stats=stats if stats is not None else {},
                **({"started_at": started_at} if started_at is not None else {}),
            )
            .returning(Run.id)
        )
    assert later_id is not None
    return int(later_id)


def _withdrew(count: int, **publish: int) -> dict[str, Any]:
    return {"withdrawn": count, "publish": dict(publish)}


WAIT = r"later run\(s\) {} of toy_source are still running or recorded no withdrawal count"
WITHDREW = r"later run\(s\) {} of toy_source withdrew works"


@pytest.mark.parametrize("all_documents", [True, False], ids=["all", "failures-only"])
@pytest.mark.parametrize(
    ("status", "verdict", "stats", "words"),
    [
        (RunStatus.RUNNING, None, None, WAIT),
        (RunStatus.SUCCEEDED, RunVerdict.QUARANTINED, {}, WAIT),  # no stats at all
        (RunStatus.SUCCEEDED, RunVerdict.PUBLISHABLE, {"publish": {}}, WAIT),
        (RunStatus.FAILED, None, {}, WAIT),  # abandoned: closed with no stats
        (RunStatus.SUCCEEDED, RunVerdict.PUBLISHABLE, {"withdrawn": "1"}, WAIT),
        (
            RunStatus.SUCCEEDED,
            RunVerdict.QUARANTINED,
            _withdrew(1, unknown_withdrawals=0),
            WITHDREW,
        ),
        (RunStatus.SUCCEEDED, RunVerdict.HELD, _withdrew(2), WITHDREW),
        (RunStatus.SUCCEEDED, None, _withdrew(1, unknown_withdrawals=0), WITHDREW),  # unjudged
        (
            RunStatus.SUCCEEDED,
            RunVerdict.PUBLISHABLE,
            _withdrew(1, unknown_withdrawals=1),
            WITHDREW,
        ),
        (RunStatus.SUCCEEDED, RunVerdict.PUBLISHABLE, _withdrew(1), WITHDREW),  # key missing
        (RunStatus.SUCCEEDED, RunVerdict.PUBLISHABLE, {"withdrawn": 1}, WITHDREW),  # no publish
        (RunStatus.FAILED, None, _withdrew(1), WITHDREW),
    ],
    ids=[
        "running",
        "no-stats",
        "no-withdrawn-key",
        "abandoned",
        "withdrawn-not-a-number",
        "quarantined",
        "held",
        "never-judged",
        "unknown-withdrawals",
        "unknown-key-missing",
        "no-publish-stats",
        "failed",
    ],
)
async def test_a_later_run_that_could_have_withdrawn_refuses_both_modes(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    broken: set[str],
    status: RunStatus,
    verdict: RunVerdict | None,
    stats: dict[str, Any] | None,
    words: str,
    all_documents: bool,
) -> None:
    past = await _quarantined_run(run_env, toy, toy_api, broken)
    later = await _insert_run(run_env, past, status=status, verdict=verdict, stats=stats)
    runs = await _count(run_env, Run)
    with pytest.raises(ReparseRefusedError, match=words.format(later)) as refused:
        await reparse_run(run_env, toy, past, all_documents=all_documents)
    assert "`lawc backfill toy_source --from 2026-01-01" in str(refused.value)
    assert await _count(run_env, Run) == runs  # nothing written


@pytest.mark.parametrize("all_documents", [True, False], ids=["all", "failures-only"])
@pytest.mark.parametrize(
    ("verdict", "stats"),
    [
        (RunVerdict.PUBLISHABLE, _withdrew(3, unknown_withdrawals=0)),  # all tombstoned
        (RunVerdict.PUBLISHABLE, _withdrew(0)),
        (RunVerdict.QUARANTINED, _withdrew(0)),
        (RunVerdict.HELD, _withdrew(0)),
        (RunVerdict.BLOCKED, _withdrew(0)),
        (None, {"withdrawn": 0}),
    ],
    ids=["tombstoned", "publishable", "quarantined", "held", "blocked", "never-judged"],
)
async def test_later_runs_that_withdrew_nothing_unknown_do_not_refuse(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    broken: set[str],
    no_network: "NoNetwork",
    verdict: RunVerdict | None,
    stats: dict[str, Any],
    all_documents: bool,
) -> None:
    past = await _quarantined_run(run_env, toy, toy_api, broken)
    await _insert_run(run_env, past, verdict=verdict, stats=stats)
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past, all_documents=all_documents)

    assert outcome.run.status == RunStatus.SUCCEEDED.value, outcome.run.error
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason


async def test_a_later_run_that_starts_after_the_first_check_fails_the_reparse_under_the_lock(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    broken: set[str],
    no_network: "NoNetwork",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    past = await _quarantined_run(run_env, toy, toy_api, broken)
    published = await _published(run_env)
    load = reparse.load_past_run
    inserted: list[int] = []

    async def load_then_a_later_run(*args: Any, **kwargs: Any) -> PastRun:
        loaded = await load(*args, **kwargs)  # the first check passes
        inserted.append(
            await _insert_run(run_env, past, verdict=RunVerdict.QUARANTINED, stats=_withdrew(1))
        )
        return loaded

    monkeypatch.setattr(reparse, "load_past_run", load_then_a_later_run)
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past, all_documents=True)

    assert outcome.run.status == RunStatus.FAILED.value
    assert outcome.run.error is not None
    assert f"later run(s) {inserted[0]} of toy_source withdrew works" in outcome.run.error
    assert (outcome.run.discovered, outcome.run.fetched) == (0, 0)
    assert outcome.publish.verdict is not RunVerdict.PUBLISHABLE
    assert await _published(run_env) == published
    async with run_env.session_factory() as session:
        staged = await session.scalar(
            select(func.count())
            .select_from(StagedItem)
            .where(StagedItem.run_id == outcome.run.run_id)
        )
    assert staged == 0


async def test_a_later_run_is_told_by_its_id_not_by_the_database_clock(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", broken: set[str]
) -> None:
    past = await _quarantined_run(run_env, toy, toy_api, broken)
    run = await _run(run_env, past)
    window = ("2026-01-01", "2026-01-31")
    args = (run_env, "toy_source", past, run.source_id, window)
    # a later run (higher id) stamped before run N, by a clock that went back: counted
    earlier = run.started_at - timedelta(hours=1)
    later = await _insert_run(
        run_env, past, verdict=RunVerdict.QUARANTINED, stats=_withdrew(1), started_at=earlier
    )
    with pytest.raises(ReparseRefusedError, match=WITHDREW.format(later)):
        await reparse.refuse_later_runs(*args)
    # seen from that later run: run N (a lower id) stamped after it and with withdrawals
    # unapplied is an earlier run, never counted
    await _set(run_env, past, stats={**run.stats, "withdrawn": 1})
    await reparse.refuse_later_runs(run_env, "toy_source", later, run.source_id, window)


async def test_the_recheck_leaves_out_only_the_reparse_s_own_running_run(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", broken: set[str]
) -> None:
    past = await _quarantined_run(run_env, toy, toy_api, broken)
    run = await _run(run_env, past)
    window = ("2026-01-01", "2026-01-31")
    own = await _insert_run(run_env, past, status=RunStatus.RUNNING)
    args = (run_env, "toy_source", past, run.source_id, window)

    await reparse.refuse_later_runs(*args, own_run=True)  # the newest running run: its own
    with pytest.raises(ReparseRefusedError, match=WAIT.format(own)):
        await reparse.refuse_later_runs(*args)
    # a running run that is not the newest is never taken for the re-parse's own
    await _insert_run(run_env, past, status=RunStatus.RUNNING)  # now the newest
    with pytest.raises(ReparseRefusedError, match=WAIT.format(own)):  # names `own` alone
        await reparse.refuse_later_runs(*args, own_run=True)


@pytest.mark.parametrize("all_documents", [True, False], ids=["all", "failures-only"])
@pytest.mark.parametrize(
    ("verdict", "changes", "words"),
    [
        (None, {"withdrawn": 1}, r"withdrew 1 work\(s\), and they are not all tombstoned"),
        (None, {"withdrawn": None}, r"recorded no withdrawal count"),
    ],
    ids=["withdrew", "no-count"],
)
async def test_run_n_s_own_unapplied_withdrawals_refuse_both_modes(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    broken: set[str],
    verdict: RunVerdict | None,
    changes: dict[str, Any],
    words: str,
    all_documents: bool,
) -> None:
    # Run N, quarantined, applied none of its withdrawals; a re-parse re-stages none.
    past = await _quarantined_run(run_env, toy, toy_api, broken)
    stats = (await _run(run_env, past)).stats
    stats = {k: v for k, v in {**stats, **changes}.items() if v is not None}
    await _set(run_env, past, stats=stats)
    runs = await _count(run_env, Run)
    with pytest.raises(ReparseRefusedError, match=words):
        await reparse_run(run_env, toy, past, all_documents=all_documents)
    assert await _count(run_env, Run) == runs


@pytest.mark.parametrize(
    ("unknown", "refused"), [(0, False), (1, True), (None, True)], ids=["0", "1", "missing"]
)
async def test_failures_only_accepts_run_n_s_withdrawals_only_when_all_are_tombstoned(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    broken: set[str],
    no_network: "NoNetwork",
    unknown: int | None,
    refused: bool,
) -> None:
    past = await _quarantined_run(run_env, toy, toy_api, broken)
    stats = (await _run(run_env, past)).stats
    publish = {**stats["publish"], "unknown_withdrawals": unknown}
    if unknown is None:
        del publish["unknown_withdrawals"]
    stats = {**stats, "withdrawn": 2, "publish": publish}
    await _set(run_env, past, verdict=RunVerdict.PUBLISHABLE, stats=stats)
    run_env.transport = no_network
    if refused:
        with pytest.raises(ReparseRefusedError, match="not all tombstoned"):
            await reparse_run(run_env, toy, past)
        return

    outcome = await reparse_run(run_env, toy, past)

    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason


async def test_staged_rows_deleted_during_the_reparse_fail_the_run(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    broken: set[str],
    no_network: "NoNetwork",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    past = await _quarantined_run(run_env, toy, toy_api, broken)
    published = await _published(run_env)
    load = reparse.load_past_run

    async def load_then_a_delete(*args: Any, **kwargs: Any) -> PastRun:
        loaded = await load(*args, **kwargs)
        async with run_env.session_factory.begin() as session:
            await session.execute(
                delete(StagedItem).where(StagedItem.run_id == past, StagedItem.native_id == "C")
            )
        return loaded

    monkeypatch.setattr(reparse, "load_past_run", load_then_a_delete)
    run_env.transport = no_network

    outcome = await reparse_run(run_env, toy, past, all_documents=True)

    assert outcome.run.status == RunStatus.FAILED.value
    assert "held 2 staged documents when the re-parse began and 1 now" in (outcome.run.error or "")
    assert outcome.publish.verdict is RunVerdict.QUARANTINED
    assert await _published(run_env) == published


@pytest.mark.parametrize("verdict", [RunVerdict.QUARANTINED, RunVerdict.PUBLISHABLE])
async def test_all_refuses_a_run_the_source_blocked_whatever_its_verdict(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    broken: set[str],
    verdict: RunVerdict,
) -> None:
    past = await _quarantined_run(run_env, toy, toy_api, broken)
    run = await _run(run_env, past)
    outcomes = {**run.stats["fetch_outcomes"], "blocked": 2}
    await _set(run_env, past, verdict=verdict, stats={**run.stats, "fetch_outcomes": outcomes})
    await _refused(run_env, toy, past, r"the source refused 2 requests.*Never work around a block")


async def test_all_refuses_a_run_whose_failures_are_not_all_named(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", broken: set[str]
) -> None:
    past = await _quarantined_run(run_env, toy, toy_api, broken)
    run = await _run(run_env, past)
    await _set(run_env, past, stats={**run.stats, "failed_snapshots": []})
    await _refused(run_env, toy, past, "names 0 of them")


async def test_past_the_cap_the_refusal_does_not_claim_an_exact_number(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    broken: set[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Which web pages a reader refused is known by the names, and those stop at the cap."""
    past = await _quarantined_run(run_env, toy, toy_api, broken)
    named = len((await _run(run_env, past)).stats["failed_snapshots"])
    monkeypatch.setattr("lawc.runs.reparse.MAX_FAILED_SNAPSHOTS", named)
    await _refused(run_env, toy, past, f"has at least {named} parse failures")


async def test_all_refuses_a_run_that_lost_staged_rows(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", broken: set[str]
) -> None:
    past = await _quarantined_run(run_env, toy, toy_api, broken)
    async with run_env.session_factory.begin() as session:
        await session.execute(
            delete(StagedItem).where(
                StagedItem.run_id == past, StagedItem.expression_native_id == A
            )
        )
    await _refused(run_env, toy, past, "holds 1 staged documents for the 2 it parsed")


async def test_all_keeps_the_existing_refusals(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", broken: set[str]
) -> None:
    await _refused(run_env, toy, 999, "there is no run 999")
    past = await _quarantined_run(run_env, toy, toy_api, broken)
    run = await _run(run_env, past)
    await _set(run_env, past, stats={**run.stats, "reparse_of": 1})
    await _refused(run_env, toy, past, "itself a re-parse of run 1")
    await _set(run_env, past, stats={**run.stats, "window": None})
    await _refused(run_env, toy, past, "has no window")


# --- integrity of a re-parsed failure (round 6) ------------------------------------ #

LAST_MODIFIED = "Thu, 01 Jan 2026 00:00:00 GMT"


@pytest.fixture
def declaring(toy: RegisteredSource) -> RegisteredSource:
    """The toy source, its feed declaring each item's `sha256`, `sha512` and `size` as
    nl_bwb's manifest does; the fetch layer verifies them on every fetch."""

    class Declaring(toy.collector_class):  # type: ignore[misc, name-defined]
        async def _feed(self, url: str, route: str) -> AsyncIterator[DocRef]:
            fetched = await self.http.get(url)
            for item in json.loads(fetched.require_body())["items"]:
                yield DocRef(
                    native_id=item["id"],
                    url=item["url"],
                    expression_native_id=item.get("version"),
                    sha256=item.get("sha256"),
                    sha512=item.get("sha512"),
                    size=item.get("size"),
                    route=route,
                )

    return replace(toy, collector_class=Declaring)


@pytest.fixture
def pairing(declaring: RegisteredSource) -> RegisteredSource:
    """`declaring`, pairing a stored file with its reference by its id (eu_cellar's
    `PairsStoredSnapshots` path, for a run that recorded no hash)."""

    class Pairing(declaring.collector_class):  # type: ignore[misc, name-defined]
        stored_snapshot_media_type = "application/json"

        def stored_snapshot_key(self, body: bytes) -> str | None:
            found = json.loads(body).get("id")  # None for the feed, also stored
            return found if isinstance(found, str) else None

        def ref_snapshot_key(self, ref: DocRef) -> str | None:
            return ref.native_id

        def ref_snapshot_ambiguity(self, ref: DocRef) -> str | None:
            return None

        def stored_snapshot_ref(self, ref: DocRef, body: bytes) -> DocRef:
            return ref

    assert isinstance(Pairing(declaring.config, cast(Any, None)), reparse.PairsStoredSnapshots)
    return replace(declaring, collector_class=Pairing)


def _declared(body: bytes, *, sha256: str | None = None, size: int | None = None) -> dict[str, Any]:
    good = hashlib.sha256(body).hexdigest()
    return {"sha256": sha256 or good, "size": size if size is not None else len(body)}


GOOD = "good"
STALE = "stale"  # hash and size both differ: the fetch layer keeps it `unverified`


async def _declaring_run(
    env: RunEnvironment,
    source: RegisteredSource,
    toy_api: "ToyApi",
    broken: set[str],
    declaration: str,
) -> int:
    """Run N of `source`: A, B and C, each declaring its digests; B fails to parse, and B's
    declaration is `declaration`. Quarantined (1 of 3 failed)."""
    for name in ("A", "B", "C"):
        body = toy_api.document(name)
        stale = declaration == STALE and name == "B"
        digests = _declared(body, sha256="0" * 64, size=len(body) + 1) if stale else _declared(body)
        toy_api.add(name, body, version=f"{name}@2026-01-01", **digests)
    toy_api.last_modified["B"] = LAST_MODIFIED
    broken.add("B")
    outcome = await run_pipeline(env, source, kind=RunKind.BACKFILL, window=WINDOW, route="all")
    assert (outcome.run.parsed, outcome.run.failed) == (2, 1)
    assert outcome.run.unverified == (1 if declaration == STALE else 0)
    assert outcome.publish.verdict is RunVerdict.QUARANTINED, outcome.publish.reason
    broken.clear()
    return outcome.run.run_id


async def _staged_integrity(env: RunEnvironment, run_id: int, native_id: str) -> Any:
    async with env.session_factory() as session:
        document = await session.scalar(
            select(StagedItem.document).where(
                StagedItem.run_id == run_id, StagedItem.native_id == native_id
            )
        )
    assert document is not None
    return document["expression"]["metadata"].get("integrity")


BOTH_MODES = pytest.mark.parametrize("all_documents", [True, False], ids=["all", "failures-only"])


@BOTH_MODES
async def test_a_verified_failure_comes_back_verified(
    run_env: RunEnvironment,
    declaring: RegisteredSource,
    toy_api: "ToyApi",
    broken: set[str],
    no_network: "NoNetwork",
    all_documents: bool,
) -> None:
    past = await _declaring_run(run_env, declaring, toy_api, broken, GOOD)
    run_env.transport = no_network

    outcome = await reparse_run(run_env, declaring, past, all_documents=all_documents)

    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason
    assert await _staged_integrity(run_env, outcome.run.run_id, "B") == {"status": "verified"}
    stats = (await _run(run_env, outcome.run.run_id)).stats
    assert (stats["unverified"], stats["publish"]["metadata_updates"]) == (0, 0)
    published = (await _published(run_env))["B@2026-01-01"]
    assert published.source_metadata["integrity"] == {"status": "verified"}


@BOTH_MODES
async def test_an_unverified_failure_still_counts_and_holds_the_run(
    run_env: RunEnvironment,
    declaring: RegisteredSource,
    toy_api: "ToyApi",
    broken: set[str],
    no_network: "NoNetwork",
    all_documents: bool,
) -> None:
    past = await _declaring_run(run_env, declaring, toy_api, broken, STALE)
    run_env.transport = no_network

    outcome = await reparse_run(run_env, declaring, past, all_documents=all_documents)

    assert outcome.run.unverified == 1
    assert (await _run(run_env, outcome.run.run_id)).stats["unverified"] == 1
    assert outcome.publish.verdict is RunVerdict.HELD, outcome.publish.reason
    assert "unverified" in (outcome.publish.reason or "")
    record = await _staged_integrity(run_env, outcome.run.run_id, "B")
    body = toy_api.document("B")
    assert record == {
        "status": "unverified",
        "algorithm": "sha256",
        "declared_hash": "0" * 64,
        "served_hash": hashlib.sha256(body).hexdigest(),
        "declared_size": len(body) + 1,
        "served_size": len(body),
        "source_last_modified": LAST_MODIFIED,
    }


@BOTH_MODES
async def test_a_failure_whose_declared_hash_now_differs_fails_as_hash_mismatch(
    run_env: RunEnvironment,
    declaring: RegisteredSource,
    toy_api: "ToyApi",
    broken: set[str],
    blobstore: InMemoryBlobStore,
    no_network: "NoNetwork",
    all_documents: bool,
) -> None:
    # The replayed feed now declares another hash for B with the same size: a fresh fetch
    # of the same bytes would raise HashMismatchError, and so does the re-parse.
    past = await _declaring_run(run_env, declaring, toy_api, broken, GOOD)
    items = [{**item, "sha256": "1" * 64} if item["id"] == "B" else item for item in toy_api.items]
    await _store_newer(run_env, blobstore, FEED, json.dumps({"items": items}).encode())
    run_env.transport = no_network

    outcome = await reparse_run(run_env, declaring, past, all_documents=all_documents)

    stats = (await _run(run_env, outcome.run.run_id)).stats
    assert stats["failures"] == {"hash_mismatch": 1}
    [failed] = stats["failed_documents"]
    assert (failed["native_id"], failed["stage"]) == ("B", "hash_mismatch")
    assert "1" * 64 in failed["reason"]
    assert outcome.run.parsed == (2 if all_documents else 0)


@BOTH_MODES
@pytest.mark.parametrize("moved", [False, True], ids=["recorded", "fetched-again"])
async def test_source_last_modified_is_the_header_stored_with_that_file(
    run_env: RunEnvironment,
    declaring: RegisteredSource,
    toy_api: "ToyApi",
    broken: set[str],
    blobstore: InMemoryBlobStore,
    no_network: "NoNetwork",
    moved: bool,
    all_documents: bool,
) -> None:
    # The fetch layer takes it from the response's Last-Modified: the re-parse takes the
    # header `fetch_state` stored with run N's file, and none once the URL names another.
    past = await _declaring_run(run_env, declaring, toy_api, broken, STALE)
    url = next(item["url"] for item in toy_api.items if item["id"] == "B")
    if moved:
        await _store_newer(run_env, blobstore, url, toy_api.document("B", text="Nieuw."))
    run_env.transport = no_network

    outcome = await reparse_run(run_env, declaring, past, all_documents=all_documents)

    record = await _staged_integrity(run_env, outcome.run.run_id, "B")
    assert record["status"] == "unverified"
    assert record["source_last_modified"] == (None if moved else LAST_MODIFIED)


@pytest.mark.parametrize(
    ("declaration", "integrity", "verdict"),
    [(GOOD, {"status": "verified"}, RunVerdict.PUBLISHABLE), (STALE, None, RunVerdict.HELD)],
    ids=["verified", "unverified"],
)
async def test_a_paired_failure_of_a_digest_declaring_source_is_verified_failures_only(
    run_env: RunEnvironment,
    pairing: RegisteredSource,
    toy_api: "ToyApi",
    broken: set[str],
    no_network: "NoNetwork",
    declaration: str,
    integrity: dict[str, str] | None,
    verdict: RunVerdict,
) -> None:
    # A run that recorded no hash for its failure (before W38): the failures-only re-parse
    # pairs B's stored file by key, as for eu_cellar, and verifies it as a fetch would.
    past = await _declaring_run(run_env, pairing, toy_api, broken, declaration)
    stats = dict((await _run(run_env, past)).stats)
    stats.pop("failed_snapshots", None)
    stats["failed_documents"] = [
        {k: v for k, v in item.items() if k != "raw_sha256"} for item in stats["failed_documents"]
    ]
    await _set(run_env, past, stats=stats)
    run_env.transport = no_network

    outcome = await reparse_run(run_env, pairing, past)

    assert outcome.reparse["reparse"]["by_key"] == 1
    assert outcome.publish.verdict is verdict, outcome.publish.reason
    assert outcome.run.unverified == (1 if declaration == STALE else 0)
    record = await _staged_integrity(run_env, outcome.run.run_id, "B")
    if integrity is not None:
        assert record == integrity
    else:
        assert record["status"] == "unverified"
        assert record["source_last_modified"] == LAST_MODIFIED


@BOTH_MODES
@pytest.mark.parametrize("declaration", [GOOD, STALE, "changed"])
async def test_a_pinned_failure_is_verified_by_the_fetch_layer_itself(
    run_env: RunEnvironment,
    companion: dict[str, Any],
    declaring: RegisteredSource,
    toy_api: "ToyApi",
    blobstore: InMemoryBlobStore,
    no_network: "NoNetwork",
    declaration: str,
    all_documents: bool,
) -> None:
    # A collector with its own fetch (nl_op's shape) re-reads a failure through that
    # fetch, pinned to run N's file: the fetcher runs `verify_body` and takes
    # Last-Modified from the pinned response, as on a fresh fetch.
    for name in ("A", "B", "C"):
        companion["meta"][name] = {"title": f"Titel {name}"}
    run_env.transport = companion["transport"]
    past = await _declaring_run(
        run_env, declaring, toy_api, companion["broken"], STALE if declaration == STALE else GOOD
    )
    if declaration == "changed":  # the replayed feed now declares another hash, same size
        items = [
            {**item, "sha256": "1" * 64} if item["id"] == "B" else item for item in toy_api.items
        ]
        await _store_newer(run_env, blobstore, FEED, json.dumps({"items": items}).encode())
    run_env.transport = no_network

    outcome = await reparse_run(run_env, declaring, past, all_documents=all_documents)

    stats = (await _run(run_env, outcome.run.run_id)).stats
    assert stats["reparse"]["by_recorded_hash"] == (0 if declaration == "changed" else 1)
    if declaration == "changed":
        assert stats["failures"] == {"hash_mismatch": 1}
        return
    assert stats["reparse"]["companion_served"] == 1  # B's, through the pinned fetch
    record = await _staged_integrity(run_env, outcome.run.run_id, "B")
    assert outcome.run.unverified == (1 if declaration == STALE else 0)
    if declaration == GOOD:
        assert record == {"status": "verified"}
        assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason
    else:
        assert (record["status"], record["source_last_modified"]) == ("unverified", LAST_MODIFIED)
        assert outcome.publish.verdict is RunVerdict.HELD, outcome.publish.reason

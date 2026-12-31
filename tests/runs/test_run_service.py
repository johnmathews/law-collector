"""`run_source`: one run of one source against Postgres, with the toy API mocked.

A run writes its `run` row (status, counts, schema versions, `finished_at` exactly when
the status leaves `running`), stores raw snapshots in the blob store and `raw_snapshot`,
records each fetch in `fetch_state`, and hands documents and withdrawals to a sink. It
leaves `verdict` NULL for W10 and writes no expressions (W6).
"""

import asyncio
import json
import re
import shlex
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from prometheus_client import REGISTRY
from sqlalchemy import func, select
from sqlalchemy.exc import OperationalError

from lawc import cli
from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.base import DocRef, DocRefKind
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Expression, FetchOutcome, FetchState, RawSnapshot, Run, RunKind, Source
from lawc.runs import service
from lawc.runs.service import (
    CollectingSink,
    RunEnvironment,
    RunOutcome,
    run_source,
)

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi


async def _runs(env: RunEnvironment) -> list[Run]:
    async with env.session_factory() as session:
        return list((await session.scalars(select(Run).order_by(Run.id))).all())


async def _the_run(env: RunEnvironment) -> Run:
    [run] = await _runs(env)
    return run


async def _count(env: RunEnvironment, model: Any) -> int:
    async with env.session_factory() as session:
        return int(await session.scalar(select(func.count()).select_from(model)) or 0)


async def test_a_run_records_everything_but_the_verdict(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", blobstore: InMemoryBlobStore
) -> None:
    toy_api.add("A")
    toy_api.add("B")
    toy_api.withdraw("C")
    sink = CollectingSink()

    outcome = await run_source(run_env, toy, kind=RunKind.MANUAL, sink=sink)

    assert outcome.status == "succeeded"
    assert (outcome.discovered, outcome.fetched, outcome.parsed, outcome.failed) == (3, 2, 2, 0)
    [run] = await _runs(run_env)
    assert run.id == outcome.run_id
    assert run.status == "succeeded"
    assert run.kind == "manual"
    assert run.verdict is None  # W10 judges the run
    assert run.finished_at is not None and run.finished_at >= run.started_at
    assert (run.discovered_count, run.fetched_count, run.parsed_count) == (3, 2, 2)
    assert (run.failed_count, run.changed_count) == (0, 0)
    assert run.schema_versions == {"toy-1": 2}
    assert run.stats["withdrawn"] == 1
    assert run.stats["route"] == "changes"
    assert run.stats["fetch_outcomes"] == {"ok": 3}  # the feed and two documents
    assert run.stats["required_fields"]["provisions.text"] == {"blank": 0, "total": 2}
    assert "schema_drift" not in run.stats

    async with run_env.session_factory() as session:
        source = await session.scalar(select(Source).where(Source.key == "toy_source"))
        assert source is not None and source.jurisdiction == "XX"
    # Every fetched body is in the blob store and in raw_snapshot; nothing is published.
    assert blobstore.writes == 3
    assert await _count(run_env, RawSnapshot) == 3
    assert await _count(run_env, FetchState) == 3
    assert await _count(run_env, Expression) == 0

    assert [doc.work.native_id for _, doc in sink.documents] == ["A", "B"]
    assert [raw.blob_key is not None for raw, _ in sink.documents] == [True, True]
    assert [(ref.native_id, ref.kind) for ref in sink.withdrawals] == [("C", DocRefKind.WITHDRAWN)]


async def test_the_second_run_sends_conditional_requests(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", blobstore: InMemoryBlobStore
) -> None:
    toy_api.add("A")
    toy_api.etags["A"] = '"v1"'
    await run_source(run_env, toy, kind=RunKind.MANUAL)
    sink = CollectingSink()

    second = await run_source(run_env, toy, kind=RunKind.MANUAL, sink=sink)

    last_document_request = [r for r in toy_api.requests if r.url.path == "/docs/A.json"][-1]
    assert last_document_request.headers["if-none-match"] == '"v1"'
    assert second.parsed == 1
    [(raw, _)] = sink.documents
    assert raw.not_modified is True
    assert raw.body == toy_api.document("A")
    async with run_env.session_factory() as session:
        state = await session.scalar(select(FetchState).where(FetchState.url.endswith("/A.json")))
    assert state is not None
    assert state.last_outcome == FetchOutcome.NOT_MODIFIED
    assert state.etag == '"v1"'
    assert state.raw_sha256 == raw.sha256


async def test_an_undeclared_schema_version_is_recorded_as_drift(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    # F15: toy-3 is not in source.toml, and the toy parser cannot read it either. The
    # run still records the version the file declares.
    toy_api.add("A")
    toy_api.add("B", toy_api.document("B", schema="toy-3"))

    outcome = await run_source(run_env, toy, kind=RunKind.MANUAL)

    assert outcome.schema_drift == {"toy-3": 1}
    [run] = await _runs(run_env)
    assert run.schema_versions == {"toy-1": 1, "toy-3": 1}
    assert run.stats["schema_drift"] == {"undeclared": {"toy-3": 1}, "declared": ["toy-1", "toy-2"]}
    assert run.failed_count == 1
    assert run.stats["failures"] == {"parse": 1}


async def test_document_failures_are_counted_and_the_run_still_succeeds(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    toy_api.add("GONE")
    toy_api.statuses["GONE"] = 404
    toy_api.add("BROKEN", b"{not json")
    toy_api.add("BAD_HASH", sha256="0" * 64)

    outcome = await run_source(run_env, toy, kind=RunKind.MANUAL)

    assert outcome.status == "succeeded"
    assert (outcome.fetched, outcome.parsed, outcome.failed) == (2, 1, 3)
    [run] = await _runs(run_env)
    assert run.stats["failures"] == {"fetch": 1, "parse": 1, "hash_mismatch": 1}
    assert run.stats["fetch_outcomes"] == {"ok": 3, "not_found": 1}
    failed = {item["native_id"]: item for item in run.stats["failed_documents"]}
    assert failed["GONE"]["stage"] == "fetch"
    assert "not_found" in failed["GONE"]["reason"]
    assert failed["BROKEN"]["stage"] == "parse"
    assert failed["BROKEN"]["raw_sha256"] is not None  # evidence for an incident bundle
    assert failed["BAD_HASH"]["stage"] == "hash_mismatch"


async def test_the_laws_with_an_unreadable_document_are_counted_once_each(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    for language in ("nl", "en", "de"):
        toy_api.add(f"A-{language}", b"{not json", work="A", version=f"A.{language}")
    toy_api.add("B", b"{not json")
    toy_api.add("GONE")
    toy_api.statuses["GONE"] = 404  # not delivered: that says nothing about the format

    await run_source(run_env, toy, kind=RunKind.MANUAL)

    run = await _the_run(run_env)
    assert run.stats["failures"] == {"fetch": 1, "parse": 4}
    assert run.stats["unreadable_works"] == 2


async def test_an_unverified_document_is_counted_but_not_failed(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The toy feed declares only a hash; declare a size too, as nl_bwb's manifests do, so
    # a hash that disagrees along with the size is a stale declaration (W34).
    async def fetch(self: Any, ref: DocRef) -> Any:
        return await self.http.snapshot(ref.model_copy(update={"size": 3}))

    monkeypatch.setattr(type(toy.create()), "fetch", fetch)
    toy_api.add("A")
    toy_api.add("STALE", sha256="0" * 64)
    before = REGISTRY.get_sample_value("lawc_fetch_unverified_total", {"source": toy.key}) or 0.0
    sink = CollectingSink()

    outcome = await run_source(run_env, toy, kind=RunKind.MANUAL, sink=sink)

    assert (outcome.fetched, outcome.parsed, outcome.failed) == (2, 2, 0)
    assert outcome.unverified == 1
    assert outcome.summary()["unverified"] == 1
    run = await _the_run(run_env)
    assert run.stats["unverified"] == 1
    assert run.stats["failures"] == {}
    assert run.stats["fetch_outcomes"] == {"ok": 3}
    documents = {document.work.native_id: document for _, document in sink.documents}
    integrity = documents["STALE"].expression.metadata["integrity"]
    assert isinstance(integrity, dict)
    assert (integrity["status"], integrity["algorithm"], integrity["declared_size"]) == (
        "unverified",
        "sha256",
        3,
    )
    assert "integrity" not in documents["A"].expression.metadata  # declared no hash: none
    after = REGISTRY.get_sample_value("lawc_fetch_unverified_total", {"source": toy.key})
    assert after == before + 1


async def test_a_run_without_unverified_documents_records_zero(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    outcome = await run_source(run_env, toy, kind=RunKind.MANUAL)
    assert outcome.unverified == 0
    assert (await _the_run(run_env)).stats["unverified"] == 0


async def test_a_discovery_failure_fails_the_run(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.feed_status = 403  # a block: the fetch layer reports `blocked`

    outcome = await run_source(run_env, toy, kind=RunKind.SCHEDULED)

    assert outcome.status == "failed"
    [run] = await _runs(run_env)
    assert run.status == "failed"
    assert run.finished_at is not None
    assert run.error is not None and "blocked" in run.error
    assert run.stats["fetch_outcomes"] == {"blocked": 1}


async def test_a_run_that_fails_in_discovery_says_what_it_skipped(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """The count can be the reason that it failed: works without a date, say."""
    plain: Any = toy.collector_class

    class Skips(plain):  # type: ignore[misc]
        skipped: Counter[str]

        async def discover(
            self, since: datetime, *, route: str | None = None
        ) -> AsyncIterator[DocRef]:
            self.skipped = Counter(no_celex=2)
            async for ref in super().discover(since, route=route):
                yield ref

    toy_api.feed_status = 500
    outcome = await run_source(run_env, replace(toy, collector_class=Skips), kind=RunKind.MANUAL)

    assert outcome.status == "failed"
    assert (await _the_run(run_env)).stats["skipped"] == {"no_celex": 2}


async def test_duplicate_refs_are_fetched_once(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    toy_api.items.append(dict(toy_api.items[0]))
    outcome = await run_source(run_env, toy, kind=RunKind.MANUAL)
    assert (outcome.discovered, outcome.fetched) == (1, 1)
    [run] = await _runs(run_env)
    assert run.stats["duplicates"] == 1


async def test_since_follows_the_last_successful_run(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    first = await run_source(run_env, toy, kind=RunKind.SCHEDULED)
    assert first.since is not None
    lookback = datetime.now(UTC) - first.since
    assert timedelta(days=2) <= lookback < timedelta(days=2, minutes=5)

    second = await run_source(run_env, toy, kind=RunKind.SCHEDULED)
    [first_run, _] = await _runs(run_env)
    assert second.since == first_run.started_at - timedelta(hours=48)
    query = [r for r in toy_api.requests if r.url.path == "/changes"][-1].url.params["since"]
    assert datetime.fromisoformat(query) == second.since


async def _started(run_env: RunEnvironment, run_id: int, at: datetime, **stats: Any) -> None:
    """Move a run's start, and set keys of its stats (None removes one)."""
    async with run_env.session_factory.begin() as session:
        run = await session.get(Run, run_id)
        assert run is not None
        run.started_at = at
        merged = {**run.stats, **stats}
        run.stats = {key: value for key, value in merged.items() if value is not None}


async def test_a_run_on_another_route_does_not_move_since(
    run_env: RunEnvironment, toy: RegisteredSource
) -> None:
    """W46: another route can miss what only the primary lists, so the next run reads from
    the last primary run. A run without a recorded route went through the primary."""
    now = datetime.now(UTC)
    primary = await run_source(run_env, toy, kind=RunKind.SCHEDULED)
    await _started(run_env, primary.run_id, now - timedelta(days=5))
    other = await run_source(run_env, toy, kind=RunKind.MANUAL, route="all")
    await _started(run_env, other.run_id, now - timedelta(days=1))

    after = await run_source(run_env, toy, kind=RunKind.SCHEDULED)
    assert after.since == now - timedelta(days=5) - timedelta(hours=48)

    await _started(run_env, after.run_id, now - timedelta(days=3), route=None)
    latest = await run_source(run_env, toy, kind=RunKind.SCHEDULED)
    assert latest.since == now - timedelta(days=3) - timedelta(hours=48)


async def test_a_backfill_does_not_move_since(
    run_env: RunEnvironment, toy: RegisteredSource
) -> None:
    """A backfill without `--route` records the primary route's name, but read only its
    own window: the days since the last primary run are still to be read."""
    now = datetime.now(UTC)
    primary = await run_source(run_env, toy, kind=RunKind.SCHEDULED)
    await _started(run_env, primary.run_id, now - timedelta(days=5))
    window = (date(2020, 1, 1), date(2020, 12, 31))
    backfill = await run_source(run_env, toy, kind=RunKind.BACKFILL, window=window)
    await _started(run_env, backfill.run_id, now - timedelta(days=1))
    recorded = [run.stats["route"] for run in await _runs(run_env)]
    assert recorded == ["changes", "changes"]

    after = await run_source(run_env, toy, kind=RunKind.SCHEDULED)
    assert after.since == now - timedelta(days=5) - timedelta(hours=48)


async def test_without_a_primary_run_the_first_runs_days_are_read_again(
    run_env: RunEnvironment, toy: RegisteredSource
) -> None:
    """W46: a source whose primary never succeeded reads from the `since` of its earliest run,
    so days that only another route has read are read again."""
    now = datetime.now(UTC)
    for days in (6, 1):
        since = now - timedelta(days=days + 3)
        run = await run_source(run_env, toy, kind=RunKind.MANUAL, since=since, route="all")
        await _started(run_env, run.run_id, now - timedelta(days=days))
    first = await run_source(run_env, toy, kind=RunKind.SCHEDULED)
    assert first.since == now - timedelta(days=9)


async def test_the_run_counts_its_fetch_outcomes_per_host(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    toy_api.add("B")
    toy_api.statuses["B"] = 404
    await run_source(run_env, toy, kind=RunKind.MANUAL)
    run = await _the_run(run_env)
    assert run.stats["fetch_outcomes"] == {"ok": 2, "not_found": 1}
    assert run.stats["fetch_outcomes_by_host"] == {"toy.example.test": {"ok": 2, "not_found": 1}}


async def test_an_explicit_since_and_route(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    since = datetime(2026, 12, 1, tzinfo=UTC)
    outcome = await run_source(run_env, toy, kind=RunKind.MANUAL, since=since, route="all")
    assert outcome.since == since
    assert toy_api.requests[0].url.path == "/all"
    [run] = await _runs(run_env)
    assert run.stats["route"] == "all"


async def test_a_backfill_uses_its_window(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    outcome = await run_source(
        run_env, toy, kind=RunKind.BACKFILL, window=(date(2020, 1, 1), date(2020, 12, 31))
    )
    assert outcome.status == "succeeded"
    assert toy_api.requests[0].url.params["from"] == "2020-01-01"
    assert toy_api.requests[0].url.params["to"] == "2020-12-31"
    [run] = await _runs(run_env)
    assert run.kind == "backfill"
    assert run.stats["window"] == ["2020-01-01", "2020-12-31"]


async def test_argument_mistakes_are_refused_before_a_run_starts(
    run_env: RunEnvironment, toy: RegisteredSource
) -> None:
    with pytest.raises(ValueError, match="window"):
        await run_source(run_env, toy, kind=RunKind.BACKFILL)
    with pytest.raises(ValueError, match="window"):
        await run_source(
            run_env, toy, kind=RunKind.MANUAL, window=(date(2020, 1, 1), date(2020, 1, 2))
        )
    with pytest.raises(ValueError, match="after"):
        await run_source(
            run_env, toy, kind=RunKind.BACKFILL, window=(date(2020, 2, 1), date(2020, 1, 1))
        )
    with pytest.raises(ValueError, match="route"):
        await run_source(run_env, toy, kind=RunKind.MANUAL, route="nope")
    assert await _runs(run_env) == []


async def test_a_run_abandoned_by_a_dead_process_is_closed(
    run_env: RunEnvironment, toy: RegisteredSource
) -> None:
    await run_source(run_env, toy, kind=RunKind.MANUAL)
    async with run_env.session_factory() as session, session.begin():
        source_id = await session.scalar(select(Source.id).where(Source.key == "toy_source"))
        assert source_id is not None
        session.add(Run(source_id=source_id, kind=RunKind.SCHEDULED))

    await run_source(run_env, toy, kind=RunKind.MANUAL)

    runs = await _runs(run_env)
    abandoned = runs[1]
    assert abandoned.status == "failed"
    assert abandoned.finished_at is not None
    assert abandoned.error is not None and "abandoned" in abandoned.error
    assert [r.status for r in runs] == ["succeeded", "failed", "succeeded"]


def test_outcome_summary_is_json() -> None:
    outcome = RunOutcome(
        run_id=1,
        source_key="toy_source",
        kind=RunKind.MANUAL,
        status="succeeded",
        since=datetime(2026, 12, 1, tzinfo=UTC),
        discovered=1,
        fetched=1,
        parsed=1,
        failed=0,
        withdrawn=0,
        schema_versions={"toy-1": 1},
        schema_drift={},
        error=None,
    )
    assert outcome.summary()["since"] == "2026-12-01T00:00:00+00:00"
    assert outcome.summary()["schema_drift"] == {}


async def test_off_policy_hosts_and_invalid_documents_are_counted_not_fatal(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    # A feed that points outside the source's hosts is refused by the fetch layer.
    toy_api.add("A", url="https://elsewhere.example.test/docs/A.json")
    # The collector parses this, but the NormalizedDocument rejects "dutch" as a language.
    body = json.loads(toy_api.document("B"))
    body["language"] = "dutch"
    toy_api.add("B", body=json.dumps(body).encode())
    toy_api.add("C")

    outcome = await run_source(run_env, toy, kind=RunKind.MANUAL)

    assert (outcome.status, outcome.fetched, outcome.parsed, outcome.failed) == (
        "succeeded",
        2,
        1,
        2,
    )
    run = await _the_run(run_env)
    assert run.stats["failures"] == {"host_not_allowed": 1, "invalid_document": 1}
    invalid = [f for f in run.stats["failed_documents"] if f["stage"] == "invalid_document"]
    assert "language" in invalid[0]["reason"]
    assert run.schema_versions == {"toy-1": 2}


@pytest.mark.parametrize("stopped", ["", "while it collects", "while it closes"])
async def test_a_run_that_cannot_be_closed_names_the_command_with_its_own_id(
    stopped: str,
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    await run_source(run_env, toy, kind=RunKind.MANUAL)  # so that this one is run 2
    toy_api.feed_gate = asyncio.Event()

    async def away(*args: object) -> None:
        if stopped == "while it closes":
            running.cancel()
            await asyncio.sleep(10)
        raise OperationalError("UPDATE run", {}, Exception("the database is starting up"))

    monkeypatch.setattr(service, "_finish_run", away)
    toy_api.feed_entered.clear()
    running = asyncio.create_task(run_source(run_env, toy, kind=RunKind.MANUAL))
    await asyncio.wait_for(toy_api.feed_entered.wait(), timeout=10)
    if stopped == "while it collects":
        running.cancel()
    toy_api.feed_gate.set()
    ended = asyncio.CancelledError if stopped == "while it closes" else OperationalError
    with pytest.raises(ended):
        await running
    [line] = [r.getMessage() for r in caplog.records if "could not be confirmed" in r.getMessage()]
    [command] = re.findall(r"`(lawc [^`]+)`", line)
    args = cli._parser().parse_args(shlex.split(command)[1:])
    assert (args.command, args.runs_command, args.run_id) == ("runs", "cancel", 2)


async def test_a_cancelled_run_is_closed_as_cancelled(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    # A worker shutting down cancels the job: the row must still leave `running`.
    toy_api.feed_gate = asyncio.Event()
    task = asyncio.create_task(run_source(run_env, toy, kind=RunKind.SCHEDULED))
    await asyncio.wait_for(toy_api.feed_entered.wait(), timeout=10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    run = await _the_run(run_env)
    assert (run.status, run.error) == ("cancelled", "cancelled")
    assert run.finished_at is not None
    # And the lock went with it.
    toy_api.feed_gate.set()
    assert (await run_source(run_env, toy, kind=RunKind.MANUAL)).status == "succeeded"

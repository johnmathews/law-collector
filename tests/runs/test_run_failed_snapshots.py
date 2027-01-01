"""What a run keeps for a later re-parse, and the hooks a re-parse runs with (W38).

- Every `parse` or `invalid_document` failure keeps `(expression_native_id, raw_sha256)`
  in `run.stats["failed_snapshots"]`, up to 10,000, so `lawc reparse` can pair a failed
  document with its stored file by hash.
- `RunEnvironment.fetch_state_store`, `fetch_metrics` and `extra_stats` let a run keep
  `fetch_state` as it is, count its fetches away from the process's `/metrics`, and add
  keys to its `stats`. Left unset, a run behaves as before.
"""

from typing import TYPE_CHECKING

from prometheus_client import REGISTRY, CollectorRegistry
from sqlalchemy import func, select

from lawc.collectors.base import DocRef, NoFetchState, SourceHttp
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import FetchState, Run
from lawc.fetch.metrics import FetchMetrics
from lawc.runs.service import (
    MAX_FAILED_DOCUMENTS,
    MAX_FAILED_SNAPSHOTS,
    DocumentUnavailableError,
    RunEnvironment,
    _Tally,
    run_source,
)

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi

TOY_HOST = "toy.example.test"


def _requests(registry: CollectorRegistry) -> float:
    value = registry.get_sample_value(
        "lawc_fetch_requests_total", {"host": TOY_HOST, "status_class": "2xx"}
    )
    return value or 0.0


async def _run(env: RunEnvironment, run_id: int) -> Run:
    async with env.session_factory() as session:
        run = await session.get(Run, run_id)
    assert run is not None
    return run


def test_parse_failures_keep_their_snapshot_up_to_the_cap(toy: RegisteredSource) -> None:
    tally = _Tally(source=toy, run_id=1, sink=None)
    ref = DocRef(native_id="A", url="https://toy.example.test/docs/A.json")
    for number in range(MAX_FAILED_SNAPSHOTS + 5):
        version = ref.model_copy(update={"expression_native_id": f"A@{number}"})
        tally.fail("parse", version, "broken", f"{number:064x}")
    tally.fail("fetch", ref, "gone")  # not a parse failure: nothing to re-parse

    assert len(tally.failed_snapshots) == MAX_FAILED_SNAPSHOTS
    assert tally.failed_snapshots[0] == ["A@0", f"{0:064x}"]
    assert len(tally.failed_documents) == MAX_FAILED_DOCUMENTS
    assert tally.failures["parse"] == MAX_FAILED_SNAPSHOTS + 5


def test_invalid_documents_keep_their_snapshot_and_a_failure_without_bytes_does_not(
    toy: RegisteredSource,
) -> None:
    tally = _Tally(source=toy, run_id=1, sink=None)
    ref = DocRef(
        native_id="A", url="https://toy.example.test/docs/A.json", expression_native_id="v"
    )
    tally.fail("invalid_document", ref, "bad", "a" * 64)
    tally.fail("parse", ref, "no bytes")
    assert tally.failed_snapshots == [["v", "a" * 64]]


async def test_a_run_records_its_failed_snapshots(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    toy_api.add("BROKEN", b"{not json", version="BROKEN@1")

    outcome = await run_source(run_env, toy)

    run = await _run(run_env, outcome.run_id)
    [failed] = run.stats["failed_documents"]
    assert run.stats["failed_snapshots"] == [["BROKEN@1", failed["raw_sha256"]]]


async def test_a_run_without_parse_failures_records_an_empty_list(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    outcome = await run_source(run_env, toy)
    assert (await _run(run_env, outcome.run_id)).stats["failed_snapshots"] == []


async def test_the_hooks_keep_fetch_state_and_metrics_and_add_stats(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    private = CollectorRegistry()
    before = _requests(REGISTRY)
    run_env.fetch_state_store = NoFetchState()
    run_env.fetch_metrics = FetchMetrics(private)
    run_env.extra_stats = lambda: {"reparse_of": 7}

    outcome = await run_source(run_env, toy)

    assert outcome.parsed == 1
    async with run_env.session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(FetchState)) == 0
    assert _requests(private) == 2  # the feed and the document
    assert _requests(REGISTRY) == before
    assert (await _run(run_env, outcome.run_id)).stats["reparse_of"] == 7


async def test_without_the_hooks_fetch_state_and_metrics_are_kept(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    before = _requests(REGISTRY)
    outcome = await run_source(run_env, toy)
    async with run_env.session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(FetchState)) == 2
    assert _requests(REGISTRY) == before + 2
    assert "reparse_of" not in (await _run(run_env, outcome.run_id)).stats


async def test_a_document_unavailable_names_its_own_stage(toy: RegisteredSource) -> None:
    tally = _Tally(source=toy, run_id=1, sink=None)
    ref = DocRef(native_id="A", url="https://toy.example.test/docs/A.json")

    class Unavailable:
        http = SourceHttp.offline()

        async def fetch(self, ref: DocRef) -> None:
            raise DocumentUnavailableError("snapshot_missing", "no stored file")

    await tally.handle(Unavailable(), ref)  # type: ignore[arg-type]

    assert tally.failures == {"snapshot_missing": 1}
    [failed] = tally.failed_documents
    assert (failed["stage"], failed["reason"]) == ("snapshot_missing", "no stored file")

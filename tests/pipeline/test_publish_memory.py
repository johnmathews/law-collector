"""Publish memory is bounded (W26): it does not grow with the run's size.

On 2026-12-16 a 2-day `nl_bwb` run (990 law versions, 361,829 provisions) was OOM-killed
while publishing: the whole run's staged documents were read into one list. Publishing
now streams the staged items one at a time and empties the session's identity map after
each, so what it holds is one document's working set plus small per-change state (the
pending events and the ids the applier keeps), never the run's text.

Two measurements, each comparing a run of N documents with one of 10N, every document a
new work with many long provisions:

- the Python heap's peak during `publish_run` (tracemalloc), above what was allocated when
  it started. Before W26 it grew about tenfold with the run; now the larger run's peak
  stays within a small margin of the smaller one's. The margin (half the small run's
  peak) is far below the tenfold growth and far above the noise (warm caches: a first
  publish runs before either measured one);
- the ORM objects the session holds when each item starts: none carried over from the
  items before it.
"""

import tracemalloc
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from lawc.db.models import RunVerdict
from lawc.db.session import create_session_factory
from lawc.pipeline.apply import Applier
from lawc.pipeline.staging import StagedEntry
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.pipeline.conftest import PipelineHarness

N = 8
PROVISIONS = 40
TEXT = 1500  # characters per provision: about 60 kB of text per document


@pytest.fixture(name="harness")
async def pooled_harness(
    fresh_database_url: str, harness: "PipelineHarness"
) -> AsyncIterator["PipelineHarness"]:
    """The pipeline harness on one pooled connection.

    The shared harness opens a connection per staged item (NullPool), about 200 here: on
    a developer's machine that churn adds to the full suite's load on Docker Desktop's
    port forwarding (journal 261216-w26 §6). The measurement is the same either way.
    """
    engine = create_async_engine(fresh_database_url, pool_size=1, max_overflow=1)
    env = RunEnvironment(
        engine=engine,
        session_factory=create_session_factory(engine),
        blobstore=harness.env.blobstore,
    )
    try:
        yield type(harness)(env=env, source=harness.source)
    finally:
        await engine.dispose()


def _articles(work: int) -> list[tuple[str, None, str]]:
    return [
        (str(number), None, f"Artikel {number} van wet {work}. " + "x" * TEXT)
        for number in range(1, PROVISIONS + 1)
    ]


async def _publish_measured(harness: "PipelineHarness", prefix: str, count: int) -> int:
    """Stage `count` documents in a run and publish it; return the heap's peak above start."""
    items = [
        harness.document(f"{prefix}{index}", articles=_articles(index)) for index in range(count)
    ]
    run_id = await harness.run(*items)
    del items
    tracemalloc.start()
    try:
        start, _ = tracemalloc.get_traced_memory()
        tracemalloc.reset_peak()
        outcome = await harness.publish(run_id)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert outcome.verdict is RunVerdict.PUBLISHABLE
    assert outcome.changes.new_works == count
    return peak - start


async def test_the_publish_peak_does_not_grow_with_the_run(harness: "PipelineHarness") -> None:
    await _publish_measured(harness, "warm", 2)  # SQLAlchemy's and asyncpg's caches
    small = await _publish_measured(harness, "small", N)
    large = await _publish_measured(harness, "large", 10 * N)
    print(f"publish peak: {N} documents {small:,} B, {10 * N} documents {large:,} B")
    assert large < small * 1.5, (small, large)


async def test_no_orm_object_is_carried_from_one_item_to_the_next(
    harness: "PipelineHarness", monkeypatch: pytest.MonkeyPatch
) -> None:
    held: list[int] = []
    apply = Applier.apply

    async def counting(self: Applier, entry: StagedEntry) -> Any:
        held.append(len(self.session.identity_map) + len(self.session.new))
        return await apply(self, entry)

    monkeypatch.setattr(Applier, "apply", counting)
    items = [harness.document(f"W{index}", articles=_articles(index)) for index in range(N)]
    outcome = await harness.publish(await harness.run(*items))
    assert outcome.changes.new_works == N
    assert held == [0] * N

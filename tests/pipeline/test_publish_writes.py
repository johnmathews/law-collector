"""Publishing writes little to disk (issue #81): bulk-write settings and the merge after it.

The full-text index on `provision_version` is far larger than Postgres's cache, so adding
entries a few at a time rewrites its pages over and over. A publish therefore collects
them in a large pending list, merges them with a large `work_mem`, and empties the list
once it has committed (docs/pipeline.md §1.2). These tests check that the settings reach
the transactions that apply a run and no other, and that the list is empty afterwards.
"""

import logging
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from lawc.db.models import ProvisionVersion, RunVerdict, Work
from lawc.db.session import create_session_factory
from lawc.pipeline import publish
from lawc.pipeline.apply import Applier
from lawc.pipeline.errors import PublishFailedError
from lawc.pipeline.publish import release_run, takedown
from lawc.pipeline.staging import StagedEntry
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.pipeline.conftest import FixedVerdict, PipelineHarness

SETTINGS = ("gin_pending_list_limit", "work_mem")
DEFAULTS = ("4MB", "4MB")
RAISED = ("64MB", "64MB")


async def _settings(session: AsyncSession) -> tuple[str, ...]:
    row = (await session.execute(select(*(func.current_setting(name) for name in SETTINGS)))).one()
    return tuple(row)


@pytest.fixture(name="harness")
async def one_connection_harness(
    fresh_database_url: str, harness: "PipelineHarness"
) -> AsyncIterator["PipelineHarness"]:
    """The harness on a pool of one connection, so a setting that leaked would be seen."""
    engine = create_async_engine(fresh_database_url, pool_size=1, max_overflow=0)
    env = RunEnvironment(
        engine=engine,
        session_factory=create_session_factory(engine),
        blobstore=harness.env.blobstore,
    )
    try:
        yield type(harness)(env=env, source=harness.source)
    finally:
        await engine.dispose()


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, ...]]:
    """The settings in force each time an item is applied."""
    values: list[tuple[str, ...]] = []
    apply = Applier.apply

    async def recording(self: Applier, entry: StagedEntry) -> Any:
        values.append(await _settings(self.session))
        return await apply(self, entry)

    monkeypatch.setattr(Applier, "apply", recording)
    return values


async def _pending_pages(harness: "PipelineHarness") -> int:
    """Pages in the search index's pending list, read from the index's own metapage."""
    async with harness.env.session_factory.begin() as session:
        await session.execute(text("CREATE EXTENSION IF NOT EXISTS pageinspect"))
        pages = await session.scalar(
            text(
                "SELECT n_pending_pages FROM "
                "gin_metapage_info(get_raw_page('ix_provision_version_text_search', 0))"
            )
        )
    assert pages is not None
    return int(pages)


async def test_a_publish_raises_both_settings_for_its_transaction_only(
    harness: "PipelineHarness", seen: list[tuple[str, ...]]
) -> None:
    await harness.publish_items(harness.document("A"), harness.document("B"))
    assert seen == [RAISED, RAISED]
    async with harness.env.session_factory() as session:  # the same pooled connection
        assert await _settings(session) == DEFAULTS


async def test_a_release_raises_both_settings_for_its_transaction_only(
    harness: "PipelineHarness",
    fixed_verdict: "type[FixedVerdict]",
    seen: list[tuple[str, ...]],
) -> None:
    held = await harness.publish_items(
        harness.document("A"), provider=fixed_verdict(RunVerdict.HELD)
    )
    seen.clear()
    await release_run(harness.env.session_factory, held.run_id)
    assert seen == [RAISED]
    async with harness.env.session_factory() as session:
        assert await _settings(session) == DEFAULTS


async def test_a_takedown_keeps_the_defaults(harness: "PipelineHarness") -> None:
    await harness.publish_items(harness.document("A"))
    work = await harness.work("A")
    async with harness.env.session_factory.begin() as session:
        assert await takedown(session, work_id=work.id)
        assert await _settings(session) == DEFAULTS


async def test_rows_wait_in_the_pending_list_until_they_are_merged(
    harness: "PipelineHarness", monkeypatch: pytest.MonkeyPatch
) -> None:
    """What the next tests' zero means: without the merge, the list is not empty."""

    async def no_merge(session_factory: object, **_: object) -> None:
        return None

    monkeypatch.setattr(publish, "_merge_pending_list", no_merge)
    await harness.publish_items(harness.document("A"))
    assert await _pending_pages(harness) > 0


async def test_the_pending_list_is_merged_after_a_publish(harness: "PipelineHarness") -> None:
    await harness.publish_items(harness.document("A"))
    assert await harness.count(ProvisionVersion) == 1
    assert await _pending_pages(harness) == 0


async def test_the_pending_list_is_merged_after_a_held_run_and_its_release(
    harness: "PipelineHarness", fixed_verdict: "type[FixedVerdict]"
) -> None:
    held = await harness.publish_items(
        harness.document("A"), provider=fixed_verdict(RunVerdict.HELD)
    )
    assert await harness.count(ProvisionVersion) == 0
    assert await _pending_pages(harness) == 0  # rolled-back entries stay in it otherwise
    await release_run(harness.env.session_factory, held.run_id)
    assert await harness.count(ProvisionVersion) == 1
    assert await _pending_pages(harness) == 0


async def test_the_pending_list_is_merged_after_a_release_that_fails(
    harness: "PipelineHarness",
    fixed_verdict: "type[FixedVerdict]",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = await harness.publish_items(
        harness.document("A"), harness.withdrawal("Z"), provider=fixed_verdict(RunVerdict.HELD)
    )

    async def broken(self: object, entry: object) -> None:
        raise RuntimeError("disk full")

    monkeypatch.setattr(Applier, "_withdrawal", broken)
    with pytest.raises(PublishFailedError, match="disk full"):
        await release_run(harness.env.session_factory, held.run_id)
    assert await _pending_pages(harness) == 0


async def test_a_merge_that_fails_leaves_the_run_published(
    harness: "PipelineHarness",
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(publish, "TEXT_SEARCH_INDEX", "no_such_index")
    with caplog.at_level(logging.WARNING, logger="lawc.pipeline"):
        outcome = await harness.publish_items(harness.document("A"))
    assert outcome.published
    assert await harness.count(Work) == 1
    assert (await harness.the_run(outcome.run_id)).verdict is RunVerdict.PUBLISHABLE
    (record,) = [r for r in caplog.records if "pending list" in r.getMessage()]
    assert record.levelno == logging.WARNING
    assert record.__dict__["run_id"] == outcome.run_id


async def test_the_index_named_is_the_models(harness: "PipelineHarness") -> None:
    async with harness.env.session_factory() as session:
        method = await session.scalar(
            text(
                "SELECT am.amname FROM pg_class c JOIN pg_am am ON am.oid = c.relam "
                "WHERE c.oid = to_regclass(:name)"
            ),
            {"name": publish.TEXT_SEARCH_INDEX},
        )
    assert method == "gin"

"""`lawc reparse nl_op --expressions FILE`: published publications read again from storage.

End to end on a private Postgres database. Two publications are collected with an older reader,
which takes the words of `marked` without its signs. The correction then reads them with today's.
Its network fails on any call, so nothing is asked from the publisher. What any correction does
is tested with eu_cellar (`test_cellar_correct.py`); here is what nl_op adds."""

from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.base import NormalizedDocument, RawSnapshot
from lawc.collectors.nl_op.collector import NlOpCollector
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import ChangeEvent, Expression, RunKind, RunVerdict
from lawc.db.models import RawSnapshot as RawSnapshotRow
from lawc.db.repository import Repository
from lawc.db.session import create_session_factory
from lawc.fetch import ManualClock
from lawc.marked_text import MARKED_CHANGES, runs
from lawc.pipeline import DefaultVerdictProvider, release_run, run_pipeline
from lawc.runs.correct import correct_expressions
from lawc.runs.reparse import ReparseRefusedError
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.collectors.nl_op.conftest import Kit, OpApi

MARKED, PLAIN = "stcrt-2025-23558", "stb-2026-454"


class NoNetwork(httpx2.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        msg = f"a correction sent a request: {request.method} {request.url}"
        raise AssertionError(msg)


def without_signs(document: NormalizedDocument) -> NormalizedDocument:
    def bare(text: str | None) -> str | None:
        return text and "".join(piece for _, piece in runs(text))

    metadata = {k: v for k, v in document.expression.metadata.items() if k != MARKED_CHANGES}
    return document.model_copy(
        update={
            "provisions": tuple(
                p.model_copy(
                    update={
                        "number": bare(p.number),
                        "heading": bare(p.heading),
                        "text": bare(p.text),
                    }
                )
                for p in document.provisions
            ),
            "expression": document.expression.model_copy(update={"metadata": metadata}),
        }
    )


@dataclass
class Published:
    env: RunEnvironment
    source: RegisteredSource

    async def correct(self, *names: str) -> Any:
        self.env.transport, self.env.clock = NoNetwork(), None
        return await correct_expressions(
            self.env, self.source, names, verdicts=DefaultVerdictProvider()
        )

    async def row(self, name: str) -> tuple[Expression, str]:
        async with self.env.session_factory() as session:
            [found] = await session.scalars(select(Expression).where(Expression.native_id == name))
            provisions = await Repository(session).provisions_of(found.id)
            return found, "\n".join(provision.text for provision in provisions)


@pytest.fixture
async def published(
    fresh_database_url: str,
    nl_op: RegisteredSource,
    kit: "type[Kit]",
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[Published]:
    api: OpApi = kit.Api()
    api.serve(PLAIN)
    api.files[MARKED] = kit.fixture_raw("stcrt_stop_marked")
    record = kit.recorded("metadata-stcrt-2026-24909-n1.xml")
    api.metadata[MARKED] = record.replace(b"stcrt-2026-24909-n1", MARKED.encode())
    for name, collection, group, title in (
        (MARKED, "stcrt", "2025", "Staatscourant"),
        (PLAIN, "stb", "2026", "Staatsblad"),
    ):
        row = {"id": name, "collection": collection, "group": group, "name": title}
        api.by_identifier[name] = kit.sru_response([row])
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    env = RunEnvironment(
        engine=engine,
        session_factory=create_session_factory(engine),
        blobstore=InMemoryBlobStore(),
        transport=api.transport(),
        clock=ManualClock(),
    )
    real = NlOpCollector.parse

    def older(collector: NlOpCollector, raw: RawSnapshot) -> NormalizedDocument:
        return without_signs(real(collector, raw))

    with monkeypatch.context() as patch:
        patch.setattr(NlOpCollector, "parse", older)
        outcome = await run_pipeline(
            env,
            nl_op,
            kind=RunKind.BACKFILL,
            route="sru",
            works=[MARKED, PLAIN],
            verdicts=DefaultVerdictProvider(),
        )
    assert (outcome.run.parsed, outcome.run.failed) == (2, 0), outcome.run
    try:
        yield Published(env, nl_op)
    finally:
        await engine.dispose()


async def test_a_correction_brings_the_signs_and_says_so_after_the_release(
    published: Published,
) -> None:
    before, old = await published.row(MARKED)
    assert MARKED_CHANGES not in before.source_metadata
    assert "{+" not in old

    outcome = await published.correct(MARKED, PLAIN)

    assert (outcome.run.parsed, outcome.run.failed) == (2, 0), outcome.run
    assert outcome.publish.verdict is RunVerdict.HELD
    assert (await published.row(MARKED))[1] == old

    released = await release_run(published.env.session_factory, outcome.run.run_id)

    assert (released.changes.corrections, released.changes.unchanged) == (1, 1)
    after, new = await published.row(MARKED)
    assert "[-" in new and "{+" in new
    assert "".join(piece for _, piece in runs(new)).split() == old.split()
    assert after.source_metadata == {**before.source_metadata, MARKED_CHANGES: True}
    assert (after.title, after.raw_sha256) == (before.title, before.raw_sha256)
    async with published.env.session_factory() as session:
        events = list(
            await session.scalars(
                select(ChangeEvent).where(ChangeEvent.run_id == outcome.run.run_id)
            )
        )
    assert events and all(event.details["correction"] is True for event in events)


async def test_a_text_that_has_no_signs_any_more_does_not_say_so(
    published: Published, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = await published.correct(MARKED)
    await release_run(published.env.session_factory, first.run.run_id)
    real = NlOpCollector.parse
    monkeypatch.setattr(NlOpCollector, "parse", lambda c, raw: without_signs(real(c, raw)))

    second = await published.correct(MARKED)
    await release_run(published.env.session_factory, second.run.run_id)

    row, text = await published.row(MARKED)
    assert MARKED_CHANGES not in row.source_metadata
    assert "{+" not in text


async def test_a_record_from_after_the_run_is_not_used(published: Published) -> None:
    async with published.env.session_factory.begin() as session:
        later = datetime.now(UTC) + timedelta(days=1)
        await session.execute(update(RawSnapshotRow).values(created_at=later))
    with pytest.raises(ReparseRefusedError, match=f"no stored metadata .*{MARKED}"):
        await published.correct(MARKED)


def test_only_a_metadata_record_names_its_publication(
    nl_op: RegisteredSource, kit: "type[Kit]"
) -> None:
    collector = nl_op.create()
    assert isinstance(collector, NlOpCollector)
    record = kit.metadata_url("kst", "36625", "kst-36625-1")
    assert collector.described_works(record) == ["kst-36625-1"]
    for other in (
        kit.xml_url("kst", "36625", "kst-36625-1"),
        record.replace("https://", "https://elsewhere."),
        f"{record}/more",
        record.replace("/36625/", "//"),
        nl_op.config.endpoint("sru"),
    ):
        assert collector.described_works(other) == []

"""W8 acceptance criterion 2: a recorded event file with a `Verwijderd` item gives a
tombstone and exactly one `withdrawn` event.

End to end on a private Postgres database: the real nl_op collector discovers through a
mock of the repository, and `run_pipeline` stages, judges (W10's health evaluator, the
default provider) and publishes (W6), twice.

- **Run 1, 2026-12-10.** A synthesised event file publishes `stcrt-2026-29643` and 29
  other Staatscourant notices. The source withdrew 29643's text on 2026-12-11 and its
  XML now answers 404, so the mock serves a stand-in under its identifier: the
  Staatscourant fixture's XML, and the fixture's recorded metadata with the identifier
  changed. In run 2 it answers 404 again, or redirects to the host root as the live
  repository does (2026-12-24): discovery confirms a withdrawal either way (W20, W45).
  Thirty works make the one withdrawal 3% of the collection, under nl_op's change
  threshold of 5%, so the hold rule is exercised with its real setting.
- **Run 2, 2026-12-11.** The recorded (trimmed) event file of 2026-12-11. It removes the
  XML of `stcrt-2026-29643` (and of `stcrt-2026-32012`, which run 1 never saw) and adds
  the five national publications that have golden fixtures, among 19 decentralised and
  6 other out-of-scope publications.
"""

from collections.abc import AsyncIterator, Callable
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import ChangeEvent, RunVerdict, Tombstone, Work
from lawc.db.session import create_session_factory
from lawc.fetch import ManualClock
from lawc.pipeline import run_pipeline
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.collectors.nl_op.conftest import Kit, OpApi

VICTIM = "stcrt-2026-29643"
OTHERS = [f"stcrt-2026-2{n:04d}" for n in range(9001, 9030)]  # 29 stand-in notices


def stand_in(kit: "type[Kit]", api: "OpApi", identifier: str) -> None:
    """Serve the Staatscourant fixture under another identifier."""
    api.files[identifier] = kit.fixture_raw("stcrt_rectification")
    metadata = kit.recorded("metadata-stcrt-2026-24909-n1.xml")
    api.metadata[identifier] = metadata.replace(
        b'content="stcrt-2026-24909-n1"', f'content="{identifier}"'.encode()
    )


@pytest.fixture
def api(kit: "type[Kit]") -> "OpApi":
    api = kit.Api()
    events = []
    for n, identifier in enumerate([VICTIM, *OTHERS]):
        stand_in(kit, api, identifier)
        events += kit.published("stcrt", "2026", identifier, f"09:{n:02d}:00+01:00")
    api.events["2026-12-10"] = kit.event_file("2026-12-10", events)
    for identifier in kit.publications:
        api.serve(identifier)
    return api


@pytest.fixture
async def env(fresh_database_url: str, api: "OpApi") -> AsyncIterator[RunEnvironment]:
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


@pytest.mark.parametrize(
    ("gone", "how"),
    [
        ("404", "its XML answers 404"),
        # How the live repository answers a removed file (2026-12-24, W45).
        ("redirect-to-root", "its XML redirects to the repository root, which answers 204"),
    ],
)
async def test_a_recorded_verwijderd_tombstones_the_publication_with_one_withdrawn_event(
    env: RunEnvironment,
    api: "OpApi",
    kit: "type[Kit]",
    nl_op: RegisteredSource,
    pin_today: Callable[[date], None],
    gone: str,
    how: str,
) -> None:
    # Run 1: thirty Staatscourant notices are published.
    pin_today(date(2026, 12, 10))
    first = await run_pipeline(env, nl_op, since=datetime(2026, 12, 10, tzinfo=UTC))
    assert first.run.status == "succeeded", first.run.error
    assert first.run.fetched == 30
    assert first.publish.verdict is RunVerdict.PUBLISHABLE, first.publish.reason
    async with env.session_factory() as session:
        victim = await session.scalar(select(Work).where(Work.native_id == VICTIM))
        assert victim is not None
        assert (await session.scalars(select(Tombstone))).all() == []

    # Run 2: the recorded event file of 2026-12-11 withdraws it, and its XML is gone (404,
    # or a redirect to the host root), which discovery checks before it withdraws (W20, W45).
    pin_today(date(2026, 12, 11))
    del api.files[VICTIM]
    if gone == "redirect-to-root":
        api.file_redirects[VICTIM] = "/"
    api.events["2026-12-11"] = kit.recorded("events-2026-12-11.xml")
    second = await run_pipeline(env, nl_op, since=datetime(2026, 12, 11, tzinfo=UTC))

    assert second.run.status == "succeeded", second.run.error
    assert second.run.withdrawn == 2  # 29643 and 32012
    assert second.run.fetched == 5  # the five national publications with text
    assert second.publish.verdict is RunVerdict.PUBLISHABLE, second.publish.reason
    assert second.publish.reason.startswith("the run passed its health checks")
    assert "within the change threshold of 5%" in second.publish.reason
    assert second.publish.changes.withdrawn == 1
    assert second.publish.changes.unknown_withdrawals == 1  # 32012 was never collected

    async with env.session_factory() as session:
        tombstones = (await session.scalars(select(Tombstone))).all()
        withdrawn = (
            await session.scalars(select(ChangeEvent).where(ChangeEvent.kind == "withdrawn"))
        ).all()
    assert len(tombstones) == 1
    [tombstone] = tombstones
    assert (tombstone.work_id, tombstone.expression_id) == (victim.id, None)
    assert tombstone.reason == "source_withdrawn"
    assert tombstone.run_id == second.run.run_id
    assert tombstone.note is not None and "Verwijderd" in tombstone.note
    assert how in tombstone.note
    assert len(withdrawn) == 1
    [event] = withdrawn
    assert (event.work_id, event.run_id) == (victim.id, second.run.run_id)
    assert event.details["scope"] == "work"
    assert event.details["reason"] == "source_withdrawn"

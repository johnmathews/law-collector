"""W7 acceptance criterion 3: a version whose valid_to the source closes later is updated in
place, without a new expression row and without a change event.

End to end on a private Postgres database: the real nl_bwb collector discovers through a
mock of the two BWB hosts, `run_pipeline` stages, judges and publishes (W6), twice. The
toestand file is the recorded `BWBR0051895_2025-12-05_0`, whose einddatum the source set
on 2026-12-11, a year after the version started (the SRU-only case of F14).
"""

import hashlib
from collections.abc import AsyncIterator, Callable
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import ChangeEvent, Expression, RunVerdict
from lawc.db.session import create_session_factory
from lawc.fetch import ManualClock
from lawc.pipeline import run_pipeline
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.collectors.nl_bwb.conftest import BwbApi, Kit

BWB_ID, LABEL = "BWBR0051895", "2025-12-05_0"
ROW = {"id": BWB_ID, "label": LABEL, "start": "2025-12-05"}


@pytest.fixture
def api(kit: "type[Kit]") -> "BwbApi":
    body = kit.fixture_raw("closed_later")
    api = kit.Api(files={f"{BWB_ID}/{LABEL}": body}, etags={f"{BWB_ID}/{LABEL}": '"v1"'})
    # Before 2026-12-11 the toestand was current: the same file, an open einddatum.
    api.manifests[BWB_ID] = kit.manifest_xml(
        BWB_ID,
        [
            dict(
                ROW,
                end="9999-12-31",
                sha512=hashlib.sha512(body).hexdigest(),
                modified="2025-12-08T09:22:17+01:00",
            )
        ],
    )
    api.sru[("dcterms.modified>=2025-12-08", 1)] = kit.sru_response([dict(ROW, end="9999-12-31")])
    return api


@pytest.fixture
async def env(fresh_database_url: str, api: "BwbApi") -> AsyncIterator[RunEnvironment]:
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


async def test_a_version_closed_later_is_updated_in_place_without_a_new_expression(
    env: RunEnvironment,
    api: "BwbApi",
    kit: "type[Kit]",
    nl_bwb: RegisteredSource,
    pin_today: Callable[[date], None],
) -> None:
    # Run 1, 2025-12-08: the version is published, open-ended.
    pin_today(date(2025, 12, 8))
    first = await run_pipeline(env, nl_bwb, since=datetime(2025, 12, 8, tzinfo=UTC))
    assert first.run.status == "succeeded", first.run.error
    assert first.publish.verdict is RunVerdict.PUBLISHABLE
    async with env.session_factory() as session:
        [expression] = (await session.scalars(select(Expression))).all()
        events_before = (await session.scalars(select(ChangeEvent.kind))).all()
    assert expression.native_id == f"{BWB_ID}_{LABEL}"
    assert expression.valid_to is None
    assert list(events_before) == ["added"]

    # Run 2, 2026-12-11: SRU and the manifest now give einddatum 2026-12-04; the file is
    # byte-identical (the repository answers 304 to the conditional request).
    pin_today(date(2026, 12, 11))
    api.manifests[BWB_ID] = kit.recorded(f"manifest-{BWB_ID}.xml")
    api.sru[("dcterms.modified>=2026-12-11", 1)] = kit.sru_response([dict(ROW, end="2026-12-04")])
    second = await run_pipeline(env, nl_bwb, since=datetime(2026, 12, 11, tzinfo=UTC))

    assert second.run.status == "succeeded", second.run.error
    assert second.run.fetched == 1
    assert second.publish.verdict is RunVerdict.PUBLISHABLE
    assert second.publish.changes.metadata_updates == 1
    assert second.publish.changes.changed == 0
    async with env.session_factory() as session:
        expressions = (await session.scalars(select(Expression))).all()
        event_count = await session.scalar(select(func.count()).select_from(ChangeEvent))
    assert len(expressions) == 1  # no new expression row
    [closed] = expressions
    assert closed.id == expression.id
    assert closed.valid_to == date(2026, 12, 5)  # einddatum 2026-12-04, inclusive
    assert closed.source_metadata["einddatum"] == "2026-12-04"
    assert closed.run_id == second.run.run_id
    assert event_count == 1  # still only run 1's `added`: a date change is not a text change
    file_requests = [r for r in api.requests if r.url.path.endswith(f"{BWB_ID}_{LABEL}.xml")]
    assert [r.headers.get("if-none-match") for r in file_requests] == [None, '"v1"']

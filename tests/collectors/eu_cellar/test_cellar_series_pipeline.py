"""Blocking 2 (owner decision of 2026-12-14): successive consolidations of one act are
dated versions of one work, so the second one diffs provision by provision against the
first and adds no work.

End to end on a private Postgres database: the real eu_cellar collector discovers through
the mock CELLAR (feed, SPARQL metadata, content negotiation), and `run_pipeline` stages,
judges with `default_verdict_provider` and publishes (W6, W10), twice.

- Run 1 collects the recorded GDPR consolidation `02016R0679-20160504` (golden fixture
  `gdpr_consolidated_en`: the raw ZIP and the metadata in its hints).
- Run 2 collects a **second consolidation, derived here, not recorded**: the GDPR has
  only one consolidation in CELLAR. `derived_consolidation` copies the first one, gives it
  an invented CELLAR UUID (`DERIVED`), renames its identifiers to the date 2026-12-01
  (`02016R0679-20261201`), sets the Formex `START.DATE` to match and edits the text of
  Article 5(1)(a). Nothing is fetched to build it.

Both runs offer English only (the metadata's `format` rows are cut to `ENG|fmx4`), so
each run is one document. The second run changes the one published work, 1 of 1, above
eu_cellar's change threshold of 2%: W6 holds it, as it would hold the first days before
a backfill (docs/sources/eu-cellar.md §7), and the test releases it by hand
(`release_run`), which writes its events.
"""

import io
import json
import zipfile
from collections.abc import AsyncIterator, Callable
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import ChangeEvent, Expression, RunVerdict, Work
from lawc.db.session import create_session_factory
from lawc.fetch import ManualClock
from lawc.pipeline import release_run, run_pipeline
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.collectors.eu_cellar.conftest import CellarApi, Kit

RECORDED = "5f2552c2-cc45-11e6-ad7c-01aa75ed71a1"  # 02016R0679-20160504, as recorded
DERIVED = "d0d0d0d0-0000-4000-8000-000000000679"  # invented: no such CELLAR work
SERIES = "consolidated:32016R0679"
MAIN = "CL2016R0679EN0000020.0001.xml"
ORIGINAL = "processed lawfully, fairly and in a transparent manner"
EDITED = "processed lawfully, fairly, securely and in a transparent manner"


def fixture_metadata(kit: "type[Kit]") -> dict[str, list[str]]:
    meta = json.loads((kit.fixtures / "gdpr_consolidated_en.meta.json").read_bytes())
    metadata: dict[str, list[str]] = meta["ref"]["hints"]["metadata"]
    return {**metadata, "format": ["ENG|fmx4"]}


def derived_metadata(kit: "type[Kit]") -> dict[str, list[str]]:
    """The recorded consolidation's metadata, renamed to a version of 2026-12-01."""
    metadata = fixture_metadata(kit)
    return {
        **metadata,
        "celex": ["02016R0679-20261201"],
        "date_consolidated": ["2026-12-01"],
        "date_document": ["2026-12-01"],
        "date_entry_into_force": ["2026-12-01"],
        "eli": ["http://data.europa.eu/eli/reg/2016/679/2026-12-01"],
        "id_document": [
            "celex:02016R0679-20261201",
            "consolidation:2016R0679/20261201",
            "eli:reg/2016/679/2026-12-01",
        ],
        "modified": ["2026-12-12T10:00:00.000+01:00"],
    }


def derived_consolidation(kit: "type[Kit]") -> bytes:
    """The recorded Formex ZIP with Article 5(1)(a) edited and the new start date."""
    source = zipfile.ZipFile(
        io.BytesIO((kit.fixtures / "gdpr_consolidated_en.raw.zip").read_bytes())
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as target:
        for info in source.infolist():
            data = source.read(info.filename)
            if info.filename == MAIN:
                text = data.decode()
                assert text.count(ORIGINAL) == 1 and text.count('START.DATE="20160504"') == 1
                text = text.replace(ORIGINAL, EDITED)
                text = text.replace('START.DATE="20160504"', 'START.DATE="20261201"')
                data = text.encode()
            target.writestr(info.filename, data)
    return buffer.getvalue()


def rows(kit: "type[Kit]", uuid: str, metadata: dict[str, list[str]]) -> list[dict[str, Any]]:
    """SPARQL metadata rows, `(work, k, v)`, as the metadata query answers them."""
    work = {"type": "uri", "value": f"{kit.cellar}{uuid}"}
    return [
        {"work": work, "k": {"type": "literal", "value": key}, "v": {"type": "literal", "value": v}}
        for key, values in metadata.items()
        for v in values
    ]


def feed(kit: "type[Kit]", uuid: str, updated: str) -> bytes:
    return kit.feed_page(
        [(uuid, updated, "update", ["act_consolidated", "resource_legal"])], page=1, more=False
    )


@pytest.fixture
def api(kit: "type[Kit]") -> "CellarApi":
    gdpr = (kit.fixtures / "gdpr_consolidated_en.raw.zip").read_bytes()
    return kit.Api(
        feed={1: feed(kit, RECORDED, "2026-12-11T10:00:00.000+01:00")},
        rows=rows(kit, RECORDED, fixture_metadata(kit)),
        files={(RECORDED, "ENG", "fmx4"): gdpr},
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


def test_the_derived_consolidation_differs_from_the_recorded_one_in_article_5_only(
    kit: "type[Kit]",
) -> None:
    original = zipfile.ZipFile(
        io.BytesIO((kit.fixtures / "gdpr_consolidated_en.raw.zip").read_bytes())
    ).read(MAIN)
    derived = zipfile.ZipFile(io.BytesIO(derived_consolidation(kit))).read(MAIN)
    assert derived.decode() == original.decode().replace(ORIGINAL, EDITED).replace(
        'START.DATE="20160504"', 'START.DATE="20261201"'
    )


async def test_a_second_consolidation_modifies_provisions_of_the_series_and_adds_no_work(
    env: RunEnvironment,
    api: "CellarApi",
    kit: "type[Kit]",
    eu_cellar: RegisteredSource,
    pin_now: Callable[[datetime], None],
) -> None:
    # Run 1, 2026-12-11: the recorded consolidation is the first version of the series.
    pin_now(datetime(2026, 12, 11, 22, 0, tzinfo=UTC))
    first = await run_pipeline(env, eu_cellar, since=datetime(2026, 12, 11, tzinfo=UTC))
    assert first.run.status == "succeeded", first.run.error
    assert first.publish.verdict is RunVerdict.PUBLISHABLE, first.publish.reason
    assert first.publish.changes.new_works == 1

    # Run 2, 2026-12-12: CELLAR announces the next consolidation, a new CELLAR work.
    pin_now(datetime(2026, 12, 12, 22, 0, tzinfo=UTC))
    api.feed[1] = feed(kit, DERIVED, "2026-12-12T10:00:00.000+01:00")
    api.rows += rows(kit, DERIVED, derived_metadata(kit))
    api.files[DERIVED, "ENG", "fmx4"] = derived_consolidation(kit)
    second = await run_pipeline(env, eu_cellar, since=datetime(2026, 12, 12, tzinfo=UTC))

    assert second.run.status == "succeeded", second.run.error
    assert second.run.fetched == 1
    changes = second.publish.changes
    assert changes.new_works == 0  # the series exists: no `added` work
    assert (changes.new_versions, changes.changed, changes.changed_works) == (1, 1, 1)
    # 1 of 1 published works changed: above 2%, so W6 holds it for review.
    assert second.publish.verdict is RunVerdict.HELD, second.publish.reason
    released = await release_run(env.session_factory, second.run.run_id, reason="test")
    assert released.verdict is RunVerdict.PUBLISHABLE

    async with env.session_factory() as session:
        works = (await session.scalars(select(Work))).all()
        expressions = (
            await session.scalars(select(Expression).order_by(Expression.valid_from))
        ).all()
        events = (await session.scalars(select(ChangeEvent).order_by(ChangeEvent.id))).all()
    [work] = works
    assert (work.native_id, work.type) == (SERIES, "act_consolidated")
    assert [(e.native_id, e.valid_from, e.valid_to) for e in expressions] == [
        (f"{RECORDED}.en", date(2016, 5, 4), None),
        (f"{DERIVED}.en", date(2026, 12, 1), None),  # open: the latest start wins as of
    ]
    assert {e.work_id for e in expressions} == {work.id}
    assert not any(e.authoritative for e in expressions)

    first_events = [e for e in events if e.run_id == first.run.run_id]
    second_events = [e for e in events if e.run_id == second.run.run_id]
    assert [(e.kind, e.details["scope"]) for e in first_events] == [("added", "work")]
    assert [(e.kind, e.details["scope"], e.details["path"]) for e in second_events] == [
        ("modified", "provision", "art_5")
    ]
    [modified] = second_events
    assert modified.work_id == work.id
    assert modified.expression_id == expressions[1].id
    assert modified.previous_expression_id == expressions[0].id
    assert modified.details["expression_native_id"] == f"{DERIVED}.en"

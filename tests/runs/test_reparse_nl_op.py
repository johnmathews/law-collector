"""`lawc reparse` on nl_op (W41): the publication's metadata record, on a re-parse.

nl_op's `fetch` downloads each publication's `metadata/metadata.xml` and passes it to
`parse` in `hints["metadata"]`; `parse` refuses a reference without it. Before W41 a
re-parse rebuilt a failure from its discovered reference only, so every nl_op failure
failed again at parse. End to end with the real nl_op collector, on a private Postgres
database: two synthetic Staatsblad publications (`fixtures/nl_op/`, made up for these
tests) served by the mock repository of the nl_op tests, one of which the parser fails
on in run N (patched, as a parser bug would). The re-parse's network fails on any call.
"""

import importlib.util
from datetime import date
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from sqlalchemy import select

from lawc.collectors.base import ParseError, RawSnapshot
from lawc.collectors.nl_op.collector import NlOpCollector
from lawc.collectors.registry import RegisteredSource, load_source_package
from lawc.db.models import Expression, RunKind, RunVerdict
from lawc.db.models import RawSnapshot as RawSnapshotRow
from lawc.db.models.staging import StagedItem
from lawc.fetch import ManualClock
from lawc.pipeline import DefaultVerdictProvider, run_pipeline
from lawc.pipeline.verdicts import VerdictProvider
from lawc.runs.reparse import reparse_run
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.runs.conftest import NoNetwork

HERE = Path(__file__).resolve().parent
FIXTURES = HERE / "fixtures" / "nl_op"
PACKAGE = HERE.parents[1] / "src" / "lawc" / "collectors" / "nl_op"
DAY = date(2026, 12, 11)
GOOD, FAILS = "stb-2099-101", "stb-2099-102"
REPO = "https://repository.officiele-overheidspublicaties.nl/officielepublicaties"


def _nl_op_kit() -> ModuleType:
    """The mock repository and SRU of the nl_op tests (`tests/collectors/nl_op`)."""
    path = HERE.parent / "collectors" / "nl_op" / "conftest.py"
    spec = importlib.util.spec_from_file_location("lawc_tests_reparse_nl_op_kit", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


KIT = _nl_op_kit()


@pytest.fixture
def nl_op() -> RegisteredSource:
    return load_source_package(PACKAGE)


@pytest.fixture
def broken(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    real = NlOpCollector.parse
    ids: set[str] = set()

    def parse(self: Any, raw: RawSnapshot) -> Any:
        if raw.ref.native_id in ids:
            msg = f"a parser bug on {raw.ref.native_id}"
            raise ParseError(msg)
        return real(self, raw)

    monkeypatch.setattr(NlOpCollector, "parse", parse)
    return ids


def _api() -> Any:
    rows = [
        {"id": identifier, "collection": "stb", "group": "2099", "name": "Staatsblad"}
        for identifier in (GOOD, FAILS)
    ]
    api = KIT.OpApi(sru={(DAY.isoformat(), None, 1): KIT.sru_response(rows)})
    for identifier in (GOOD, FAILS):
        api.files[identifier] = (FIXTURES / f"{identifier}.xml").read_bytes()
        api.metadata[identifier] = (FIXTURES / f"metadata-{identifier}.xml").read_bytes()
    return api


async def _past_run(
    env: RunEnvironment,
    nl_op: RegisteredSource,
    broken: set[str],
    no_network: "NoNetwork",
    verdicts: VerdictProvider | None = None,
) -> int:
    """Run N: a one-day backfill through the default route (as `lawc backfill` without
    `--route` runs it) that fails to parse FAILS; the parser is fixed afterwards."""
    api = _api()
    env.transport, env.clock = api.transport(), ManualClock()
    broken.add(FAILS)
    outcome = await run_pipeline(
        env, nl_op, kind=RunKind.BACKFILL, window=(DAY, DAY), verdicts=verdicts
    )
    assert (outcome.run.parsed, outcome.run.failed) == (1, 1), outcome.run
    broken.clear()
    env.transport, env.clock = no_network, None
    return outcome.run.run_id


async def _published(env: RunEnvironment) -> dict[str, Expression]:
    async with env.session_factory() as session:
        return {row.native_id or "": row for row in await session.scalars(select(Expression))}


async def test_all_rereads_a_quarantined_nl_op_run_with_its_metadata(
    run_env: RunEnvironment,
    nl_op: RegisteredSource,
    broken: set[str],
    no_network: "NoNetwork",
    real_network: list[httpx2.Request],
) -> None:
    past = await _past_run(run_env, nl_op, broken, no_network)  # 1 of 2 failed: quarantined
    async with run_env.session_factory() as session:
        [staged_ref] = (
            await session.scalars(select(StagedItem.ref).where(StagedItem.run_id == past))
        ).all()
    assert staged_ref["hints"]["metadata"]  # run N's fetch left the record in the ref

    outcome = await reparse_run(run_env, nl_op, past, all_documents=True)

    assert real_network == []  # nothing left the process (NoNetwork is never called)
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason
    assert (outcome.run.parsed, outcome.run.failed) == (2, 0)
    stats = outcome.reparse["reparse"]
    assert stats["selection"] == "all"
    assert (stats["from_staged"], stats["by_recorded_hash"]) == (1, 1)
    assert stats["discovery_served"] == 1  # the SRU day page
    assert stats["companion_served"] == 1  # FAILS's metadata.xml
    assert stats["companion_newer_than_run"] == {"count": 0, "urls": []}
    published = await _published(run_env)
    assert sorted(published) == [GOOD, FAILS]
    assert published[GOOD].title == "Synthetisch besluit 101"
    assert published[FAILS].title == "Synthetisch besluit 102"
    assert published[FAILS].published_on == DAY
    assert published[FAILS].source_url == f"{REPO}/stb/2099/{FAILS}/1/xml/{FAILS}.xml"
    async with run_env.session_factory() as session:
        stored = await session.get(RawSnapshotRow, published[FAILS].raw_sha256)
    assert stored is not None and published[FAILS].retrieved_at == stored.created_at


async def test_the_failures_only_reparse_of_nl_op_parses(
    run_env: RunEnvironment,
    nl_op: RegisteredSource,
    broken: set[str],
    no_network: "NoNetwork",
    real_network: list[httpx2.Request],
) -> None:
    # The regression: before W41 this failed at parse again, "the reference carries no
    # metadata record".
    past = await _past_run(run_env, nl_op, broken, no_network, DefaultVerdictProvider())

    outcome = await reparse_run(run_env, nl_op, past)

    assert real_network == []  # nothing left the process (NoNetwork is never called)
    assert (outcome.run.parsed, outcome.run.failed) == (1, 0), outcome.summary()
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason
    stats = outcome.reparse["reparse"]
    assert (stats["selection"], stats["by_recorded_hash"]) == ("recorded", 1)
    assert stats["companion_served"] == 1
    assert (await _published(run_env))[FAILS].title == "Synthetisch besluit 102"

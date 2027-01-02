"""Refused schema versions in a run (W43): known to the drift check, still parse failures.

A source names some versions only to refuse them (`refused_schema_versions` in
`source.toml`; nl_op's editing-tool export). The run's drift check treats them as known,
so a refused file never counts in `schema_drift`; it fails `parse`, so it counts in
`failures.parse` and `failed_snapshots`, and its name counts in `schema_versions` like any
other. A name a source neither declares nor refuses is still drift, for every source.
"""

import dataclasses
from collections.abc import AsyncIterator
from datetime import datetime
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select

from lawc.collectors.base import BaseCollector, DocRef
from lawc.collectors.registry import RegisteredSource, Registry
from lawc.db.models import Run, RunKind
from lawc.runs.replay import FixtureMeta
from lawc.runs.service import RunEnvironment, _Tally, run_source

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi

UNKNOWN = "w43/a-version-no-source-knows"
SOURCES = ["eu_cellar", "nl_bwb", "nl_op"]


@pytest.mark.parametrize("key", SOURCES)
def test_an_unknown_version_is_drift_and_declared_or_refused_ones_are_not(key: str) -> None:
    source = Registry.discover().get(key)
    config = source.config
    tally = _Tally(source=source, run_id=0, sink=None)
    for name in (*config.schema_versions, *config.refused_schema_versions, UNKNOWN, UNKNOWN):
        tally.note_version(name)
    assert tally.drift() == {UNKNOWN: 2}


def test_nl_op_refuses_the_editing_tool_export_and_it_is_not_drift() -> None:
    source = Registry.discover().get("nl_op")
    assert source.config.refused_schema_versions == ("op-refused/tangelo-document",)
    tally = _Tally(source=source, run_id=0, sink=None)
    tally.note_version("op-refused/tangelo-document")
    assert tally.drift() == {}


def _refusing(toy: RegisteredSource, name: str) -> RegisteredSource:
    """The toy source with `name` listed under `refused_schema_versions`."""
    config = toy.config.model_validate(
        {**toy.config.model_dump(), "refused_schema_versions": [name]}
    )
    return dataclasses.replace(toy, config=config)


async def test_a_refused_file_is_a_parse_failure_and_not_drift(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """`run_source` over one readable and one refused file (the toy parser refuses
    `toy-0`, which the source refuses on purpose), then the run's own stats."""
    source = _refusing(toy, "toy-0")
    toy_api.add("A")
    toy_api.add("R", toy_api.document("R", schema="toy-0"))

    outcome = await run_source(run_env, source, kind=RunKind.MANUAL)

    assert outcome.status == "succeeded"
    assert (outcome.fetched, outcome.parsed, outcome.failed) == (2, 1, 1)
    assert outcome.schema_drift == {}
    async with run_env.session_factory() as session:
        [run] = (await session.scalars(select(Run))).all()
    assert run.schema_versions == {"toy-1": 1, "toy-0": 1}
    assert run.stats["failures"] == {"parse": 1}
    [[_, raw_sha256]] = run.stats["failed_snapshots"]
    assert "schema_drift" not in run.stats
    [failed] = run.stats["failed_documents"]
    assert failed["native_id"] == "R"
    assert failed["raw_sha256"] == raw_sha256  # so `lawc reparse` can find the stored file
    assert "unknown toy schema 'toy-0'" in failed["reason"]


async def test_the_first_files_that_could_not_be_read_keep_their_whole_reference(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """With it a failed file becomes a golden fixture that the reader sees as the run did."""
    source = _refusing(toy, "toy-0")
    toy_api.add("A")
    for number in range(7):
        toy_api.add(f"R{number}", toy_api.document(f"R{number}", schema="toy-0"))
    await run_source(run_env, source, kind=RunKind.MANUAL)
    async with run_env.session_factory() as session:
        [run] = (await session.scalars(select(Run))).all()
    kept = run.stats["failed_refs"]
    failed = run.stats["failed_documents"]
    assert [k["raw_sha256"] for k in kept] == [f["raw_sha256"] for f in failed[:5]]
    meta = FixtureMeta.model_validate({k: v for k, v in kept[0].items() if k != "raw_sha256"})
    assert meta.ref.native_id == failed[0]["native_id"]
    assert (meta.ref.route, meta.source_url) == (run.stats["route"], failed[0]["url"])
    assert meta.media_type == "application/json"


async def test_a_name_that_postgres_refuses_does_not_stop_the_runs_record(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The source's list words the name, and both lists of failures keep it."""
    toy_discover = toy.collector_class.discover

    async def discover(
        self: BaseCollector, since: datetime, *, route: str | None = None
    ) -> AsyncIterator[DocRef]:
        async for ref in toy_discover(self, since, route=route):
            yield ref.model_copy(update={"name": "a\x00b" + "x" * 300})

    monkeypatch.setattr(toy.collector_class, "discover", discover)
    toy_api.add("R", toy_api.document("R", schema="toy-0"))
    await run_source(run_env, toy, kind=RunKind.MANUAL)
    async with run_env.session_factory() as session:
        [run] = (await session.scalars(select(Run))).all()
    [failed], [kept] = run.stats["failed_documents"], run.stats["failed_refs"]
    assert failed["name"] == "a\ufffdb" + "x" * 197
    assert kept["ref"]["name"] == "a\ufffdb" + "x" * 300


async def test_the_same_file_is_drift_when_the_source_does_not_refuse_it(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("R", toy_api.document("R", schema="toy-0"))

    outcome = await run_source(run_env, toy, kind=RunKind.MANUAL)

    assert outcome.schema_drift == {"toy-0": 1}
    assert outcome.failed == 1

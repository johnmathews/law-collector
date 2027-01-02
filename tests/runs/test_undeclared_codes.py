"""A document with a part of the country or a kind of provision that `source.toml` does not
declare is not published: nobody could say what its code means, or filter on it."""

import json
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select

from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Run
from lawc.runs.service import RunEnvironment, run_source

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi


@pytest.mark.parametrize(
    ("version", "article", "why"),
    [
        ({"extent": ["XX-N", "XX-E"]}, {}, "extent XX-E"),
        ({}, {"extent": ["XX-W"]}, "extent XX-W"),
        ({}, {"kind": "other"}, "kind of provision other"),
    ],
)
async def test_a_document_with_a_code_that_is_not_declared_is_unreadable(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    version: dict[str, Any],
    article: dict[str, Any],
    why: str,
) -> None:
    bad: dict[str, Any] = {**json.loads(toy_api.document("BAD")), **version}
    bad["articles"][0] |= article
    good: dict[str, Any] = {**json.loads(toy_api.document("GOOD")), "extent": ["XX-S"]}
    good["articles"][0] |= {"extent": ["XX-N"], "kind": "rule"}
    toy_api.add("BAD", json.dumps(bad).encode())
    toy_api.add("GOOD", json.dumps(good).encode())

    outcome = await run_source(run_env, toy)

    assert (outcome.parsed, outcome.failed) == (1, 1)
    async with run_env.session_factory() as session:
        run = await session.scalar(select(Run).where(Run.id == outcome.run_id))
    assert run is not None
    assert run.stats["failures"] == {"parse": 1}
    (failed,) = run.stats["failed_documents"]
    assert failed["native_id"] == "BAD"
    assert why in failed["reason"]
    assert "source.toml" in failed["reason"]

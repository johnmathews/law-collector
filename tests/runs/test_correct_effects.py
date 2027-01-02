"""`lawc reparse --expressions` mends the list of amendments that are not in a law's text yet.

On a private Postgres with the toy source: one law in two versions, each with a file of its own
that lists the amendments of its day. First with a reader that reads the lists wrong or not at all,
and then with today's.
"""

import json
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any, ClassVar

import pytest
from sqlalchemy import select

from lawc.collectors.base import DocRef, NormalizedDocument, RawSnapshot
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import EffectList, RunKind, RunVerdict, UnappliedEffect
from lawc.pipeline import Verdict, release_run, run_pipeline
from lawc.pipeline.publish import PublishOutcome
from lawc.pipeline.verdicts import RunReview
from lawc.runs.correct import correct_expressions
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.runs.conftest import NoNetwork, ToyApi

WINDOW = (date(2026, 1, 1), date(2026, 1, 31))
FILES = {"P@1": (1, ("e1", "e2")), "P@2": (3, ("e2", "e3", "e4"))}
"""The day on which each version was read, and the amendments in its file."""


class Published:
    async def judge(self, review: RunReview) -> Verdict:
        return Verdict(RunVerdict.PUBLISHABLE, "published for the test")


@pytest.fixture
def laws(toy: RegisteredSource) -> RegisteredSource:
    """The toy source with what a correction needs of a collector."""
    base: Any = toy.collector_class

    class Laws(base):  # type: ignore[misc]
        finds: ClassVar[int | None] = None  # so many of a list; None: it knows of no lists

        async def fetch(self, ref: DocRef) -> RawSnapshot:
            raw: RawSnapshot = await super().fetch(ref)
            day, _refs = FILES[ref.expression_native_id or ""]
            return replace(raw, retrieved_at=datetime(2026, 12, day, 9, tzinfo=UTC))

        def parse(self, raw: RawSnapshot) -> NormalizedDocument:
            document: NormalizedDocument = super().parse(raw)
            assert document.unapplied_effects is not None
            found = None if self.finds is None else document.unapplied_effects[: self.finds]
            return document.model_copy(update={"unapplied_effects": found})

        def work_of(self, expression_native_id: str) -> str:
            return expression_native_id.partition("@")[0]

        def described_works(self, url: str) -> Sequence[str]:
            return ["P"] if "/all?" in url else []

        async def described_documents(self, works: Sequence[str]) -> list[DocRef]:
            return [ref async for ref in self.backfill(*WINDOW)]

        def stored_snapshot_ref(self, ref: DocRef, body: bytes) -> DocRef:
            return ref

    return replace(toy, collector_class=Laws)


async def collect(
    env: RunEnvironment, laws: RegisteredSource, api: "ToyApi", *, finds: int | None
) -> None:
    """Collect and publish both versions, with a reader that finds so many amendments."""
    laws.collector_class.finds = finds  # type: ignore[attr-defined]
    for version, (day, refs) in FILES.items():
        body = json.loads(api.document("P", text="Speelgoed is rond."))
        body |= {"version": version, "valid_from": f"2026-01-{day:02}"}
        body["unapplied_effects"] = [
            {"source_id": ref, "affecting": f"Stb. 2027, {ref}"} for ref in refs
        ]
        api.add(version, json.dumps(body).encode(), work="P", version=version)
    outcome = await run_pipeline(
        env, laws, kind=RunKind.BACKFILL, window=WINDOW, route="all", verdicts=Published()
    )
    assert (outcome.run.parsed, outcome.publish.verdict) == (2, RunVerdict.PUBLISHABLE)


async def correct(
    env: RunEnvironment, laws: RegisteredSource, no_network: "NoNetwork", *versions: str
) -> PublishOutcome:
    """A correction of these versions with today's reader, and its release."""
    laws.collector_class.finds = 99  # type: ignore[attr-defined]
    before = await stored(env)
    outcome = await correct_expressions(replace(env, transport=no_network), laws, versions)
    assert outcome.publish.verdict is RunVerdict.HELD
    assert await stored(env) == before
    return await release_run(env.session_factory, outcome.run.run_id)


async def stored(env: RunEnvironment) -> tuple[list[str], int | None]:
    """The amendments of the law, and the day of the file they are from."""
    async with env.session_factory() as session:
        refs = await session.scalars(
            select(UnappliedEffect.source_ref).order_by(UnappliedEffect.source_ref)
        )
        day = await session.scalar(select(EffectList.retrieved_at))
        return list(refs), day and day.day


async def test_a_correction_mends_a_list_that_was_read_wrong(
    run_env: RunEnvironment, laws: RegisteredSource, toy_api: "ToyApi", no_network: "NoNetwork"
) -> None:
    await collect(run_env, laws, toy_api, finds=1)
    assert await stored(run_env) == (["e2"], 3)

    older = await correct(run_env, laws, no_network, "P@1")  # the list is not of this file
    assert await stored(run_env) == (["e2"], 3)
    assert older.changes.effects_added == older.changes.effects_removed == 0

    outcome = await correct(run_env, laws, no_network, "P@2")
    assert await stored(run_env) == (["e2", "e3", "e4"], 3)
    assert (outcome.changes.effects_added, outcome.changes.unchanged) == (2, 1)
    assert outcome.events == 0


async def test_a_correction_gives_a_law_its_first_list_from_the_newest_file(
    run_env: RunEnvironment, laws: RegisteredSource, toy_api: "ToyApi", no_network: "NoNetwork"
) -> None:
    """After the reader of a source learned to read them, for all laws of the source."""
    await collect(run_env, laws, toy_api, finds=None)
    await correct(run_env, laws, no_network, "P@1")
    assert await stored(run_env) == ([], None)
    await correct(run_env, laws, no_network, "P@2", "P@1")
    assert await stored(run_env) == (["e2", "e3", "e4"], 3)

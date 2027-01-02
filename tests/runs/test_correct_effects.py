"""`lawc reparse --expressions` mends the list of amendments that are not in a law's text yet.

On a private Postgres with the toy source: laws in two versions, each with a file of its own that
lists the amendments of its day. First with a reader that reads the lists wrong or not at all, and
then with today's.
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar

import pytest
from sqlalchemy import select, text

from lawc.collectors.base import DocRef, NormalizedDocument, RawSnapshot
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import EffectList, RunKind, RunVerdict, UnappliedEffect, Work
from lawc.pipeline import Verdict, release_run, run_pipeline
from lawc.pipeline.publish import PublishOutcome
from lawc.pipeline.verdicts import RunReview
from lawc.runs.correct import correct_expressions
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.runs.conftest import NoNetwork, ToyApi

WINDOW = (date(2026, 1, 1), date(2026, 1, 31))
FILES: dict[str, tuple[int, tuple[str, ...] | None]] = {
    "P@1": (1, ("e1", "e2")),
    "P@2": (3, ("e2", "e3", "e4")),
    "Q@1": (1, ("q1",)),
    "Q@2": (3, ("q1", "q2")),
    "R@1": (1, ("r1", "r2")),
    "R@2": (3, None),
}
"""The day on which each version was read, and the amendments in its file. None: it does not say."""
ALL = 99
OPERATIONS = Path(__file__).resolve().parents[2] / "docs" / "operations.md"


class Published:
    async def judge(self, review: RunReview) -> Verdict:
        return Verdict(RunVerdict.PUBLISHABLE, "published for the test")


@pytest.fixture
def laws(toy: RegisteredSource) -> RegisteredSource:
    """The toy source with what a correction needs of a collector."""
    base: Any = toy.collector_class

    class Laws(base):  # type: ignore[misc]
        # So many of the list of a version; None: it does not see that there is one.
        finds: ClassVar[Mapping[str, int | None]] = {}

        async def fetch(self, ref: DocRef) -> RawSnapshot:
            raw: RawSnapshot = await super().fetch(ref)
            day, _refs = FILES[ref.expression_native_id or ""]
            return replace(raw, retrieved_at=datetime(2026, 12, day, 9, tzinfo=UTC))

        def parse(self, raw: RawSnapshot) -> NormalizedDocument:
            document: NormalizedDocument = super().parse(raw)
            listed = document.unapplied_effects
            number = self.finds.get(document.expression.native_id or "", ALL)
            found = None if listed is None or number is None else listed[:number]
            return document.model_copy(update={"unapplied_effects": found})

        def work_of(self, expression_native_id: str) -> str:
            return expression_native_id.partition("@")[0]

        def described_works(self, url: str) -> Sequence[str]:
            return ["P", "Q", "R"] if "/all?" in url else []

        async def described_documents(self, works: Sequence[str]) -> list[DocRef]:
            return [ref async for ref in self.backfill(*WINDOW)]

        def stored_snapshot_ref(self, ref: DocRef, body: bytes) -> DocRef:
            return ref

    return replace(toy, collector_class=Laws)


async def collect(
    env: RunEnvironment, laws: RegisteredSource, api: "ToyApi", **finds: int | None
) -> None:
    """Collect and publish these laws. `P1=1`: the reader finds one amendment in the file of P@1."""
    told = {f"{name[0]}@{name[1]}": number for name, number in finds.items()}
    laws.collector_class.finds = told  # type: ignore[attr-defined]
    for version in told:
        day, refs = FILES[version]
        body = json.loads(api.document(version[0], text="Speelgoed is rond."))
        body |= {"version": version, "valid_from": f"2026-01-{day:02}"}
        if refs is not None:
            body["unapplied_effects"] = [
                {"source_id": ref, "affecting": f"Stb. 2027, {ref}"} for ref in refs
            ]
        api.add(version, json.dumps(body).encode(), work=version[0], version=version)
    outcome = await run_pipeline(
        env, laws, kind=RunKind.BACKFILL, window=WINDOW, route="all", verdicts=Published()
    )
    assert (outcome.run.parsed, outcome.publish.verdict) == (len(told), RunVerdict.PUBLISHABLE)


async def correct(
    env: RunEnvironment, laws: RegisteredSource, no_network: "NoNetwork", *versions: str
) -> PublishOutcome:
    """A correction of these versions with today's reader, and its release."""
    laws.collector_class.finds = {}  # type: ignore[attr-defined]
    before = await stored(env)
    outcome = await correct_expressions(replace(env, transport=no_network), laws, versions)
    assert outcome.publish.verdict is RunVerdict.HELD
    assert await stored(env) == before
    return await release_run(env.session_factory, outcome.run.run_id)


async def stored(env: RunEnvironment) -> dict[str, tuple[int, list[str]]]:
    """Of each law with a list: the day of the file it is from, and its amendments."""
    async with env.session_factory() as session:
        lists = await session.execute(
            select(Work.id, Work.native_id, EffectList.retrieved_at).join(
                EffectList, EffectList.work_id == Work.id
            )
        )
        found = {}
        for work_id, law, day in lists.all():
            refs = await session.scalars(
                select(UnappliedEffect.source_ref)
                .where(UnappliedEffect.work_id == work_id)
                .order_by(UnappliedEffect.source_ref)
            )
            found[law] = (day.day, list(refs))
        return found


async def test_a_correction_mends_a_list_that_was_read_wrong(
    run_env: RunEnvironment, laws: RegisteredSource, toy_api: "ToyApi", no_network: "NoNetwork"
) -> None:
    await collect(run_env, laws, toy_api, P1=1, P2=1)
    assert await stored(run_env) == {"P": (3, ["e2"])}

    older = await correct(run_env, laws, no_network, "P@1")  # the list is not of this file
    assert await stored(run_env) == {"P": (3, ["e2"])}
    assert older.changes.effects_added == older.changes.effects_removed == 0

    outcome = await correct(run_env, laws, no_network, "P@2")
    assert await stored(run_env) == {"P": (3, ["e2", "e3", "e4"])}
    assert (outcome.changes.effects_added, outcome.changes.unchanged) == (2, 1)
    assert outcome.events == 0


async def test_a_correction_gives_a_law_its_first_list_from_the_newest_file(
    run_env: RunEnvironment, laws: RegisteredSource, toy_api: "ToyApi", no_network: "NoNetwork"
) -> None:
    """After the reader of a source learned to read them, for all laws of the source."""
    await collect(run_env, laws, toy_api, P1=None, P2=None)
    await correct(run_env, laws, no_network, "P@1")
    assert await stored(run_env) == {}
    await correct(run_env, laws, no_network, "P@2", "P@1")
    assert await stored(run_env) == {"P": (3, ["e2", "e3", "e4"])}


async def test_a_correction_finds_the_list_that_was_missed_in_the_newest_file(
    run_env: RunEnvironment, laws: RegisteredSource, toy_api: "ToyApi", no_network: "NoNetwork"
) -> None:
    """The stored one is from the file before it, which the reader could read."""
    await collect(run_env, laws, toy_api, Q1=ALL, Q2=None)
    assert await stored(run_env) == {"Q": (1, ["q1"])}
    await correct(run_env, laws, no_network, "Q@2")
    assert await stored(run_env) == {"Q": (3, ["q1", "q2"])}


async def test_the_query_in_the_docs_names_the_documents_that_mend_every_list(
    run_env: RunEnvironment, laws: RegisteredSource, toy_api: "ToyApi", no_network: "NoNetwork"
) -> None:
    """P's list is of its newest file, and was read wrong. Q's is of an older file, as the one in
    the newest was missed. R's is of an older file as well, and the newest has none."""
    await collect(run_env, laws, toy_api, P1=1, P2=1, Q1=ALL, Q2=None, R1=1, R2=ALL)
    assert await stored(run_env) == {"P": (3, ["e2"]), "Q": (1, ["q1"]), "R": (1, ["r1"])}

    _, _, after = OPERATIONS.read_text("utf-8").partition(
        "**The amendments of all laws of a source.**"
    )
    query = after.partition("<<'SQL'\n")[2].partition("SQL\n```")[0]
    assert "<source>" in query
    async with run_env.session_factory() as session:
        names = list(await session.scalars(text(query.replace("<source>", laws.key))))
    assert names == ["P@2", "Q@1", "Q@2", "R@1", "R@2"]

    await correct(run_env, laws, no_network, *names)
    assert await stored(run_env) == {
        "P": (3, ["e2", "e3", "e4"]),
        "Q": (3, ["q1", "q2"]),
        "R": (1, ["r1", "r2"]),
    }

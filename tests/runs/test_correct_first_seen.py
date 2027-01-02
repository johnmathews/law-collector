"""`lawc reparse --expressions` for a source that publishes only its current text (`first_seen`).

Publishing gave the versions their dates, and a text that came back its number (`X~2`). The
source knows neither. A correction finds such a version, and changes nothing but its text. On a
private Postgres with the toy source, whose page is read on three days: X, Y, and X again."""

import json
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any, ClassVar

import pytest
from sqlalchemy import select

from lawc.collectors.base import DocRef, NormalizedDocument, RawSnapshot
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import ChangeEvent, ChangeKind, Expression, Run, RunKind, RunVerdict
from lawc.db.repository import Repository
from lawc.pipeline import Verdict, release_run, run_pipeline
from lawc.pipeline.verdicts import CORRECTS, RunReview
from lawc.runs.correct import correct_expressions
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.runs.conftest import NoNetwork, ToyApi

WINDOW = (date(2026, 1, 1), date(2026, 1, 31))
TEXTS = {"X": "Speelgoed is rond.", "Y": "Een bal kan stuiteren."}


class Published:
    async def judge(self, review: RunReview) -> Verdict:
        return Verdict(RunVerdict.PUBLISHABLE, "published for the test")


@pytest.fixture
def pages(toy: RegisteredSource) -> RegisteredSource:
    """The toy source with what a correction needs of a collector."""
    base: Any = toy.collector_class

    class Pages(base):  # type: ignore[misc]
        day: ClassVar[int] = 1
        misreads: ClassVar[bool] = True
        sniffed: ClassVar[list[str | None]] = []  # a run goes on after an error in this step

        async def fetch(self, ref: DocRef) -> RawSnapshot:
            raw: RawSnapshot = await super().fetch(ref)
            return replace(raw, retrieved_at=datetime(2026, 12, self.day, 9, tzinfo=UTC))

        def parse(self, raw: RawSnapshot) -> NormalizedDocument:
            assert raw.ref.expression_native_id in TEXTS  # never a name that we made
            document: NormalizedDocument = super().parse(raw)
            if not self.misreads:
                return document
            (only,) = document.provisions
            wrong = only.model_copy(update={"text": f"{only.text} [misread]"})
            return document.model_copy(update={"provisions": (wrong,)})

        def declared_schema_version(self, raw: RawSnapshot) -> str | None:
            self.sniffed.append(raw.ref.expression_native_id)
            version: str | None = super().declared_schema_version(raw)
            return version

        def work_of(self, expression_native_id: str) -> str:
            assert expression_native_id in TEXTS
            return "P"

        def described_works(self, url: str) -> Sequence[str]:
            return ["P"] if "/all?" in url else []

        async def described_documents(self, works: Sequence[str]) -> list[DocRef]:
            found = [ref async for ref in self.backfill(*WINDOW)]
            return [ref.model_copy(update={"expression_native_id": name})
                    for ref in found for name in TEXTS]  # fmt: skip

        def stored_snapshot_ref(self, ref: DocRef, body: bytes) -> DocRef:
            assert json.loads(body)["version"] == ref.expression_native_id
            return ref

    return replace(toy, collector_class=Pages)


async def read(
    env: RunEnvironment, pages: RegisteredSource, api: "ToyApi", day: int, version: str
) -> None:
    """One run that finds the page with this text on a day of December."""
    body = json.loads(api.document("P", text=TEXTS[version]))
    body |= {"version": version, "first_seen": True, "extent": ["XX-N"]}
    body["articles"][0] |= {"extent": ["XX-S"], "kind": "rule"}
    del body["valid_from"]
    api.items.clear()
    api.add("P", json.dumps(body).encode(), version=version)
    pages.collector_class.day = day  # type: ignore[attr-defined]
    outcome = await run_pipeline(
        env, pages, kind=RunKind.BACKFILL, window=WINDOW, route="all", verdicts=Published()
    )
    assert (outcome.run.failed, outcome.publish.verdict) == (0, RunVerdict.PUBLISHABLE)


async def correct(
    env: RunEnvironment, pages: RegisteredSource, no_network: "NoNetwork", *names: str
) -> int:
    """A correction with today's reader, which waits for its release."""
    pages.collector_class.misreads = False  # type: ignore[attr-defined]
    outcome = await correct_expressions(replace(env, transport=no_network), pages, names)
    assert outcome.publish.verdict is RunVerdict.HELD
    return outcome.run.run_id


async def published(env: RunEnvironment) -> dict[str | None, tuple[Any, ...]]:
    """(first day, end, extent, text) of each version."""
    async with env.session_factory() as session:
        found = {}
        for row in await session.scalars(select(Expression).order_by(Expression.observed_at)):
            (only,) = await Repository(session).provisions_of(row.id)
            end = row.valid_to.day if row.valid_to else None
            found[row.native_id] = (row.valid_from.day, end, row.extent, only.text)
        return found


async def test_a_text_that_came_back_is_corrected_in_place(
    run_env: RunEnvironment,
    pages: RegisteredSource,
    toy_api: "ToyApi",
    no_network: "NoNetwork",
) -> None:
    for day, version in ((1, "X"), (3, "Y"), (5, "X")):
        await read(run_env, pages, toy_api, day, version)
    wrong = {name: f"{text} [misread]" for name, text in TEXTS.items()}
    assert await published(run_env) == {
        "X": (1, 3, ["XX-N"], wrong["X"]),
        "Y": (3, 5, ["XX-N"], wrong["Y"]),
        "X~2": (5, None, ["XX-N"], wrong["X"]),
    }

    run_id = await correct(run_env, pages, no_network, "X", "X~2")
    await release_run(run_env.session_factory, run_id)
    assert pages.collector_class.sniffed == ["X", "Y", "X", "X", "X"]  # type: ignore[attr-defined]

    assert await published(run_env) == {
        "X": (1, 3, ["XX-N"], TEXTS["X"]),
        "Y": (3, 5, ["XX-N"], wrong["Y"]),
        "X~2": (5, None, ["XX-N"], TEXTS["X"]),
    }
    async with run_env.session_factory() as session:
        events = (
            await session.scalars(select(ChangeEvent).where(ChangeEvent.run_id == run_id))
        ).all()
        stats = (await session.get_one(Run, run_id)).stats
    assert [(event.kind, event.details["correction"]) for event in events] == [
        (ChangeKind.MODIFIED, True),
        (ChangeKind.MODIFIED, True),
    ]
    # Our own id and dates are no difference with what the reader gives.
    assert (stats[CORRECTS]["kept"], stats[CORRECTS]["unread"]) == ({}, [])


async def test_a_correction_that_waited_does_not_open_an_ended_version_again(
    run_env: RunEnvironment,
    pages: RegisteredSource,
    toy_api: "ToyApi",
    no_network: "NoNetwork",
) -> None:
    """It was read before Y was published, and it holds the dates of that time. Only its text
    counts."""
    await read(run_env, pages, toy_api, 1, "X")
    run_id = await correct(run_env, pages, no_network, "X")
    pages.collector_class.misreads = True  # type: ignore[attr-defined]
    await read(run_env, pages, toy_api, 3, "Y")
    before = await published(run_env)
    assert before["X"] == (1, 3, ["XX-N"], f"{TEXTS['X']} [misread]")

    await release_run(run_env.session_factory, run_id)

    assert await published(run_env) == before | {"X": (1, 3, ["XX-N"], TEXTS["X"])}


async def test_an_id_of_the_source_with_our_mark_in_it_is_its_own(
    run_env: RunEnvironment,
    pages: RegisteredSource,
    toy_api: "ToyApi",
    no_network: "NoNetwork",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A source that states its dates may use any id. `X~2` is ours only beside an `X` of the same
    document in the same language."""
    monkeypatch.setitem(TEXTS, "X~2", TEXTS["X"])
    for work, language, version in (("Q", "nl", "X"), ("P", "en", "X"), ("P", "nl", "X~2")):
        body = json.loads(toy_api.document(work, text=TEXTS["X"]))
        body |= {"version": version, "language": language}
        toy_api.items.clear()
        toy_api.add(work, json.dumps(body).encode(), version=version)
        await run_pipeline(
            run_env, pages, kind=RunKind.BACKFILL, window=WINDOW, route="all", verdicts=Published()
        )
    run_id = await correct(run_env, pages, no_network, "X~2")
    await release_run(run_env.session_factory, run_id)
    assert (await published(run_env))["X~2"][3] == TEXTS["X"]

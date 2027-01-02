"""One day's copy of the FCA Handbook, through `lawc.runs.collect_only.collect`.

docs/sources/uk-fca-handbook.md §4. The API is made up (`conftest.py`).
"""

import logging
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from pydantic import SecretStr
from sqlalchemy import func, select

from lawc.collectors.registry import RegisteredSource
from lawc.config import Settings
from lawc.db.models import Run, Work
from lawc.db.models.copies import FetchCopy
from lawc.db.models.staging import StagedItem
from lawc.runs.collect_only import CopyOutcome, collect
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.collectors.uk_fca_handbook.conftest import FcaApi

GLOSSARY = "get_latest_glossary"
TREE, STANDARDS = "get_all_handbook_tree", "get_all_technical_standard_tree"
WHOLE = [GLOSSARY, TREE, "prin1", "prin2a", STANDARDS, "s1c1", "s1c2"]


def json_answer(body: Any) -> httpx2.Response:
    return httpx2.Response(200, json=body)


def chapter(entity_id: Any, **more: Any) -> dict[str, Any]:
    """A node like those of the made-up trees."""
    return {"name": f"{entity_id} x", "type": "chapter", "entityId": entity_id, "parts": []} | more


async def rows(env: RunEnvironment, outcome: CopyOutcome) -> list[FetchCopy]:
    query = select(FetchCopy).where(FetchCopy.run_id == outcome.run.run_id)
    async with env.session_factory() as session:
        return list(await session.scalars(query))


async def stats(env: RunEnvironment, outcome: CopyOutcome) -> dict[str, Any]:
    async with env.session_factory() as session:
        return (await session.get_one(Run, outcome.run.run_id)).stats


async def test_a_day_keeps_every_answer_and_publishes_nothing(
    env: RunEnvironment, fca: RegisteredSource, api: "FcaApi"
) -> None:
    outcome = await collect(env, fca)
    assert outcome.complete, outcome.copies["why"]
    assert api.asked_for() == WHOLE
    found = await rows(env, outcome)
    assert len(found) == len(WHOLE)
    assert all(row.raw_sha256 is not None for row in found)
    async with env.session_factory() as session:
        for model in (StagedItem, Work):
            assert await session.scalar(select(func.count()).select_from(model)) == 0


async def test_what_is_asked(env: RunEnvironment, fca: RegisteredSource, api: "FcaApi") -> None:
    """Never with a date: it would make each day another question."""
    await collect(env, fca)
    asked = dict(zip(api.asked_for(), api.asked, strict=True))
    assert [asked[name] for name in (GLOSSARY, TREE, STANDARDS)] == [
        (GLOSSARY, {}),
        (TREE, {}),
        (STANDARDS, {}),
    ]
    assert asked["prin1"] == (
        "get_latest_handbook_provisions",
        {"chapter_id": "prin1", "is_metadata_required": True},
    )
    assert asked["s1c1"] == (
        "get_latest_technical_standard_provision",
        {"chapter_id": "s1c1", "is_metadata_required": True},
    )
    assert api.keys == {"Bearer MADE-UP-KEY.0123456789"}


async def test_a_chapter_without_an_answer_of_its_own_is_no_gap(
    env: RunEnvironment, fca: RegisteredSource, api: "FcaApi"
) -> None:
    api.answers["prin1"] = httpx2.Response(404, json={"detail": "No data found"})
    outcome = await collect(env, fca)
    assert outcome.complete
    assert outcome.copies["without_file"] == 1
    assert api.asked_for() == WHOLE


async def test_an_id_that_the_api_refuses_is_a_gap(
    env: RunEnvironment, fca: RegisteredSource, api: "FcaApi"
) -> None:
    api.answers["prin1"] = httpx2.Response(400, json={"detail": "Invalid chapter_id 'prin1'."})
    outcome = await collect(env, fca)
    assert not outcome.complete
    assert api.asked_for() == WHOLE


BROKEN = {
    "empty": json_answer({"generated_at": "2027-01-01", "tree": []}),
    "no list": json_answer({"generated_at": "2027-01-01"}),
    "another shape": json_answer([1]),
    "a node that is none": json_answer({"tree": ["prin"]}),
    "parts that are no list": json_answer({"tree": [chapter("prin1", parts=None)]}),
    "no chapters": json_answer({"tree": [chapter("hls", type="blocks")]}),
    "no id that fits": json_answer({"tree": [chapter("prin 1"), chapter(None)]}),
    "no JSON": httpx2.Response(200, text='{"tree": ['),
    "not found": httpx2.Response(404, json={"detail": "No data"}),
}


@pytest.mark.parametrize("case", BROKEN)
async def test_a_broken_tree_fails_the_run_and_costs_no_other_answer(
    env: RunEnvironment, fca: RegisteredSource, api: "FcaApi", case: str
) -> None:
    api.answers[TREE] = BROKEN[case]
    outcome = await collect(env, fca)
    assert not outcome.complete
    assert outcome.run.status == "failed"
    assert TREE in (outcome.run.error or "")
    assert api.asked_for() == [GLOSSARY, TREE, STANDARDS, "s1c1", "s1c2"]


async def test_an_empty_tree_of_standards_fails_the_run_too(
    env: RunEnvironment, fca: RegisteredSource, api: "FcaApi"
) -> None:
    api.answers[STANDARDS] = json_answer({"technical_standards": []})
    outcome = await collect(env, fca)
    assert (outcome.complete, outcome.run.status) == (False, "failed")
    assert api.asked_for() == [GLOSSARY, TREE, "prin1", "prin2a", STANDARDS]


async def test_a_sourcebook_that_lost_its_chapters_fails_the_run_after_the_others(
    env: RunEnvironment, fca: RegisteredSource, api: "FcaApi"
) -> None:
    """One that is marked as deleted may have none: the made-up standards have one."""
    tree = api.tree()
    tree["tree"].append(chapter("bs", type="blocks", parts=[chapter("cobs", type="sourcebook")]))
    api.answers[TREE] = json_answer(tree)
    outcome = await collect(env, fca)
    assert outcome.run.status == "failed"
    assert "cobs" in (outcome.run.error or "")
    assert api.asked_for() == WHOLE


async def test_a_block_that_lost_its_sourcebooks_fails_the_run_after_the_others(
    env: RunEnvironment, fca: RegisteredSource, api: "FcaApi"
) -> None:
    tree = api.tree()
    tree["tree"].append(chapter("bs", type="blocks"))
    api.answers[TREE] = json_answer(tree)
    outcome = await collect(env, fca)
    assert (outcome.complete, outcome.run.status) == (False, "failed")
    assert "'bs x' ('bs')" in (outcome.run.error or "")
    assert api.asked_for() == WHOLE


@pytest.mark.parametrize(
    ("name", "answer"),
    [
        (GLOSSARY, json_answer({"glossary": []})),
        ("prin1", json_answer({"provision": []})),
        ("s1c1", json_answer({"detail": "?"})),
        ("s1c1", httpx2.Response(200, text="{")),
    ],
)
async def test_an_answer_without_entries_makes_the_copy_incomplete(
    env: RunEnvironment, fca: RegisteredSource, api: "FcaApi", name: str, answer: httpx2.Response
) -> None:
    api.answers[name] = answer
    outcome = await collect(env, fca)
    assert not outcome.complete
    assert "1 document failed (fetch 1)" in outcome.copies["why"]
    assert api.asked_for() == WHOLE


async def test_a_chapter_that_cannot_be_asked_is_counted_and_named(
    env: RunEnvironment,
    fca: RegisteredSource,
    api: "FcaApi",
    caplog: pytest.LogCaptureFixture,
) -> None:
    wrong: list[Any] = ["prin/3", "prin 4", "p" * 65, "", None, 7, "prin5\n"]
    api.chapters += [chapter(each, name=f"PRIN wrong {n}") for n, each in enumerate(wrong)]
    with caplog.at_level(logging.WARNING, "lawc.collectors.uk_fca_handbook"):
        outcome = await collect(env, fca)
    assert (outcome.complete, outcome.run.status) == (False, "succeeded")
    [why] = outcome.copies["why"]
    assert why.startswith("7 chapters cannot be asked")
    assert "PRIN wrong 0" in why
    assert len(why) < 500
    assert api.asked_for() == WHOLE
    assert (await stats(env, outcome))["skipped"] == {
        "no id": 2,
        "an id that the API does not take": 5,
    }
    for n in range(len(wrong)):
        assert f"PRIN wrong {n}" in caplog.text


NOT_THERE = httpx2.Response(404, json={"detail": "No data found"})


@pytest.mark.parametrize(
    ("which", "name"),
    [("chapters", "the Handbook's list"), ("standards", "the list of standards")],
)
async def test_a_tree_that_names_far_fewer_chapters_is_a_gap(
    env: RunEnvironment, fca: RegisteredSource, api: "FcaApi", which: str, name: str
) -> None:
    """It is whole JSON without an empty sourcebook, so nothing else would notice."""
    assert (await collect(env, fca)).complete
    api.day = "2027-01-02"
    setattr(api, which, getattr(api, which)[:1])
    outcome = await collect(env, fca)
    assert not outcome.complete
    assert outcome.copies["why"] == [f"{name} names 1 chapters, and at least 2 are expected"]


async def test_a_glossary_that_is_not_there_is_a_gap(
    env: RunEnvironment, fca: RegisteredSource, api: "FcaApi"
) -> None:
    api.answers[GLOSSARY] = NOT_THERE
    outcome = await collect(env, fca)
    assert (outcome.complete, outcome.copies["why"]) == (False, ["the glossary is not there"])
    assert api.asked_for() == WHOLE


@pytest.mark.parametrize(
    ("chapters", "standards", "why"),
    [
        (49, 67, []),
        (50, 0, ["50 chapters of the Handbook's list are not there, and at most 49 are expected"]),
        (
            0,
            68,
            ["68 chapters of the list of standards are not there, and at most 67 are expected"],
        ),
    ],
)
async def test_more_than_one_in_twenty_chapters_that_are_not_there_are_a_gap(
    env: RunEnvironment,
    fca: RegisteredSource,
    api: "FcaApi",
    chapters: int,
    standards: int,
    why: list[str],
) -> None:
    """Some answer 404 for good, as the old lists of powers do. A fault of the API can look the
    same."""
    gone = [f"gone{n}" for n in range(chapters)], [f"old{n}" for n in range(standards)]
    api.chapters += [chapter(each) for each in gone[0]]
    api.standards += [chapter(each) for each in gone[1]]
    api.answers |= dict.fromkeys(gone[0] + gone[1], NOT_THERE)
    outcome = await collect(env, fca)
    assert (outcome.complete, outcome.copies["why"]) == (not why, why)


@pytest.mark.parametrize(
    "bad",
    [
        httpx2.Response(200, text='{"provision": [{"Id": 1'),
        json_answer({"provision": []}),
        NOT_THERE,
    ],
)
async def test_a_bad_answer_is_asked_again_by_the_next_try(
    env: RunEnvironment, fca: RegisteredSource, api: "FcaApi", bad: httpx2.Response
) -> None:
    """Of a run that is not complete: the good answers are taken over, and a bad one is not."""
    api.answers |= {"prin1": bad, "s1c1": httpx2.Response(400, json={"detail": "?"})}
    first = await collect(env, fca)
    assert not first.complete
    api.asked, api.answers = [], {}
    second = await collect(env, fca)
    assert second.complete, second.copies["why"]
    assert api.asked_for() == [TREE, "prin1", STANDARDS, "s1c1"]
    assert second.copies["taken_over"] == 3
    kept = {row.request_key: row for row in await rows(env, second)}
    assert all(row.raw_sha256 is not None for row in kept.values())


EMPTY = json_answer({"provision": []})


def revoked(chapter_id: str, mark: str = "[revoked by SI 2026/587 on 13 July 2026]") -> Any:
    return chapter(chapter_id, name=f"Article 1 Made up {mark}")


@pytest.mark.parametrize("mark", ["[revoked]", "[deleted]", "[Revoked by SI 2024/1071 ...]"])
async def test_standards_that_the_list_calls_revoked_can_be_empty(
    env: RunEnvironment, fca: RegisteredSource, api: "FcaApi", mark: str
) -> None:
    """However many there are: the number of them grows, and the list says why."""
    gone = [f"old{n}" for n in range(68)]
    api.standards += [revoked(each, mark) for each in gone]
    api.answers |= dict.fromkeys(gone, EMPTY)
    outcome = await collect(env, fca)
    assert outcome.complete, outcome.copies["why"]
    assert not outcome.copies.get("ask_again")
    counted = (await stats(env, outcome))["counted"]
    assert counted["chapters without a text"] == {"as the list says": 68, "others": 0}


@pytest.mark.parametrize(("empty", "complete"), [(67, True), (68, False)])
async def test_an_empty_standard_that_the_list_does_not_call_revoked_counts_as_not_there(
    env: RunEnvironment, fca: RegisteredSource, api: "FcaApi", empty: int, complete: bool
) -> None:
    """Two were so in the first copy. A fault of the API can look the same."""
    gone = [f"old{n}" for n in range(empty)]
    api.standards += [chapter(each) for each in gone]
    api.answers |= dict.fromkeys(gone, EMPTY)
    outcome = await collect(env, fca)
    assert outcome.complete is complete
    others = (await stats(env, outcome))["counted"]["chapters without a text"]["others"]
    assert others == empty


async def test_an_empty_chapter_of_the_handbook_is_no_answer(
    env: RunEnvironment, fca: RegisteredSource, api: "FcaApi"
) -> None:
    """There the API says it with a 404, whatever the list calls the chapter."""
    api.chapters.append(revoked("prin9"))
    api.answers["prin9"] = EMPTY
    assert not (await collect(env, fca)).complete


@pytest.mark.parametrize("marked", [True, False])
async def test_the_next_try_asks_again_only_for_an_empty_standard_that_should_have_a_text(
    env: RunEnvironment, fca: RegisteredSource, api: "FcaApi", marked: bool
) -> None:
    api.standards.append(revoked("s9c9") if marked else chapter("s9c9"))
    api.answers |= {"s9c9": EMPTY, "s1c1": httpx2.Response(400, json={"detail": "?"})}
    assert not (await collect(env, fca)).complete
    api.asked = []
    del api.answers["s1c1"]
    assert (await collect(env, fca)).complete
    assert ("s9c9" in api.asked_for()) is not marked


async def test_a_glossary_that_comes_back_completes_the_copy(
    env: RunEnvironment, fca: RegisteredSource, api: "FcaApi"
) -> None:
    api.answers[GLOSSARY] = NOT_THERE
    assert not (await collect(env, fca)).complete
    api.asked, api.answers = [], {}
    assert (await collect(env, fca)).complete
    assert api.asked_for() == [GLOSSARY, TREE, STANDARDS]


async def test_a_deleted_chapter_is_asked_all_the_same(
    env: RunEnvironment, fca: RegisteredSource, api: "FcaApi"
) -> None:
    api.standards.append(chapter("s1c3", isDeleted=True))
    api.answers["s1c3"] = httpx2.Response(404, json={"detail": "No data found"})
    outcome = await collect(env, fca)
    assert outcome.complete
    assert api.asked_for() == [*WHOLE, "s1c3"]


async def test_an_id_that_is_listed_twice_is_asked_once(
    env: RunEnvironment, fca: RegisteredSource, api: "FcaApi"
) -> None:
    api.chapters.append(chapter("prin1"))
    api.standards.append(chapter("prin1"))  # the other tree asks another route
    outcome = await collect(env, fca)
    assert outcome.complete
    assert api.asked_for() == [*WHOLE, "prin1"]
    assert (await stats(env, outcome))["skipped"] == {"listed twice": 1}


async def test_without_a_key_nothing_is_asked(
    env: RunEnvironment, fca: RegisteredSource, api: "FcaApi"
) -> None:
    empty = Settings(_env_file=None, uk_fca_handbook_api_key=SecretStr(""))
    outcome = await collect(replace(env, settings=empty), fca)
    assert not outcome.complete
    assert "LAWC_UK_FCA_HANDBOOK_API_KEY" in (outcome.run.error or "")
    assert api.asked == []


async def test_a_refused_key_stops_the_run_at_its_first_request(
    env: RunEnvironment, fca: RegisteredSource, api: "FcaApi"
) -> None:
    api.answers[GLOSSARY] = httpx2.Response(401, json={"detail": "Token has expired"})
    outcome = await collect(env, fca)
    assert (outcome.complete, outcome.run.status) == (False, "failed")
    assert api.asked_for() == [GLOSSARY]


async def test_a_chapter_that_failed_is_named_as_the_list_names_it(
    env: RunEnvironment, fca: RegisteredSource, api: "FcaApi"
) -> None:
    """Its id says little to a person, such as `s1c1`."""
    api.answers = {name: httpx2.Response(200, content=b"no JSON") for name in ("prin2a", "s1c1")}
    del api.standards[0]["name"]
    outcome = await collect(env, fca)
    assert not outcome.complete
    failed = (await stats(env, outcome))["failed_documents"]
    assert [(each["native_id"], each.get("name")) for each in failed] == [
        ("prin2a", "prin2a A made-up chapter"),
        ("s1c1", None),
    ]

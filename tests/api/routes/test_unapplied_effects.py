"""Amendments that a source knows of and has not put in a law's text yet, in every answer.

The law itself gives all of them. Every other answer gives the newest three and their number. They
are published by the real pipeline, from toy documents.
"""

import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from lawc.api.app import create_app
from lawc.config import Settings

if TYPE_CHECKING:
    from tests.api.routes.conftest import Seeder

type Get = Callable[..., Any]

TEXT = (("1", None, "De huurovereenkomst is schriftelijk."),)
ENGLISH = (("1", None, "The tenancy agreement is in writing."),)


def seen(day: int) -> datetime:
    return datetime(2026, 12, day, 9, 0, tzinfo=UTC)


def known(*refs: str, **fields: Any) -> list[dict[str, Any]]:
    return [{"source_id": ref, "affecting": f"Stb. 2027, {ref}", **fields} for ref in refs]


def law(native_id: str = "A", **fields: Any) -> dict[str, Any]:
    return {"native_id": native_id, "articles": TEXT, **fields}


def names(item: dict[str, Any]) -> list[str]:
    return [effect["affecting"].removeprefix("Stb. 2027, ") for effect in item["unapplied_effects"]]


@pytest.fixture
def get(client: TestClient, headers: dict[str, str]) -> Get:
    def read(path: str, **params: Any) -> Any:
        response = client.get(path, params=params, headers=headers)
        assert response.status_code == 200, (path, response.text)
        return response.json()

    return read


def everywhere_else(get: Get, work_id: int) -> dict[str, Any]:
    """The same law in every answer that shows it, but for the law itself."""
    work = f"/v1/works/{work_id}"
    return {
        "versions": get(f"{work}/versions"),
        "provision": get(f"{work}/provisions/art1"),
        "diff": get(f"{work}/diff", **{"from": "2026-06-01"}),
        "works": get("/v1/works")["data"][0],
        "resolve": get("/v1/resolve", id="A")["data"][0],
        "publications": get("/v1/publications", date="2026-12-11")["data"][0],
        "search": get("/v1/search", q="huurovereenkomst")["data"][0],
    }


async def test_a_law_with_500_gives_all_and_every_other_answer_three_and_the_number(
    get: Get, seed: "Seeder"
) -> None:
    refs = [f"e{number:03}" for number in range(500)]
    await seed.toy(law(published_on="2026-12-11", unapplied_effects=known(*refs)))
    work_id = await seed.work_id("A")

    whole = get(f"/v1/works/{work_id}")
    assert (len(whole["unapplied_effects"]), whole["unapplied_effects_total"]) == (500, 500)
    assert names(whole) == refs[::-1]
    for name, answer in everywhere_else(get, work_id).items():
        assert names(answer) == ["e499", "e498", "e497"], name
        assert answer["unapplied_effects_total"] == 500, name


async def test_a_law_without_any_says_none(get: Get, seed: "Seeder") -> None:
    await seed.toy(law(published_on="2026-12-11"))
    work_id = await seed.work_id("A")
    for name, answer in {
        "work": get(f"/v1/works/{work_id}"),
        **everywhere_else(get, work_id),
    }.items():
        assert (answer["unapplied_effects"], answer["unapplied_effects_total"]) == ([], 0), name


async def test_a_law_without_a_version_left_shows_none(get: Get, seed: "Seeder") -> None:
    """They belong to the text in a language, and there is no text."""
    await seed.toy(law(unapplied_effects=known("e1")))
    await seed.toy(seed.withdrawal("A", expression_native_id="A@1"))
    (item,) = get("/v1/works")["data"]
    assert item["version"] is None
    assert (item["unapplied_effects"], item["unapplied_effects_total"]) == ([], 0)


async def test_what_is_known_of_an_amendment(get: Get, seed: "Seeder") -> None:
    days = [{"on": "2027-10-01"}, {"on": "2027-04-06", "part": "for specified purposes"}]
    effect = known(
        "e1",
        affecting_url="https://toy.example.test/2027/5",
        affecting_provisions="s. 59(2)",
        affected_provisions="s. 21(2)(e)",
        effect_type="words inserted",
        requires_applied=True,
        dates=days,
        date_to_come=True,
    )
    await seed.toy(law(unapplied_effects=effect), retrieved_at=seen(14))
    assert get(f"/v1/works/{await seed.work_id('A')}")["unapplied_effects"] == [
        {
            "affecting": "Stb. 2027, e1",
            "affecting_url": "https://toy.example.test/2027/5",
            "affecting_provisions": "s. 59(2)",
            "affected_provisions": "s. 21(2)(e)",
            "effect_type": "words inserted",
            "in_force_on": "2027-04-06",
            "dates": [
                {"on": "2027-04-06", "part": "for specified purposes"},
                {"on": "2027-10-01", "part": None},
            ],
            "date_to_come": True,
            "requires_applied": True,
            "language": "nl",
            "version_id": None,
            "observed_at": "2026-12-14T09:00:00Z",
        }
    ]


async def test_a_day_still_to_be_fixed_is_not_an_unknown_day(get: Get, seed: "Seeder") -> None:
    effects = [
        *known("unknown"),
        *known("to come", date_to_come=True),
        *known("fixed", dates=[{"on": "2027-04-06"}]),
    ]
    await seed.toy(law(unapplied_effects=effects))
    found = get(f"/v1/works/{await seed.work_id('A')}")
    days = [
        (effect["in_force_on"], len(effect["dates"]), effect["date_to_come"])
        for effect in found["unapplied_effects"]
    ]
    assert dict(zip(names(found), days, strict=True)) == {
        "unknown": (None, 0, False),
        "to come": (None, 0, True),
        "fixed": ("2027-04-06", 1, False),
    }


@pytest.mark.parametrize("index", ["on", "off"])
async def test_the_newest_come_first(
    get: Get, seed: "Seeder", sessions: async_sessionmaker[AsyncSession], index: str
) -> None:
    """First what was seen last, then what starts last, then the later row. No day comes last.
    Also when Postgres does not read them from the index, which has this order."""
    first = [
        *known("no day"),
        *known("late", dates=[{"on": "2028-01-01"}]),
        *known("early", dates=[{"on": "2027-01-01"}]),
    ]
    await seed.toy(law(unapplied_effects=first), retrieved_at=seen(14))
    second = [
        *known("new without a day", "another without a day"),
        *known("new", dates=[{"on": "2026-01-01"}]),
        *first,
    ]
    await seed.toy(law(unapplied_effects=second), retrieved_at=seen(15))
    async with sessions.begin() as session:
        database = await session.scalar(text("SELECT current_database()"))
        await session.execute(text(f'ALTER DATABASE "{database}" SET enable_indexscan = {index}'))
    work_id = await seed.work_id("A")
    order = ["new", "another without a day", "new without a day", "late", "early", "no day"]
    assert names(get(f"/v1/works/{work_id}")) == order
    assert names(get(f"/v1/works/{work_id}/versions")) == order[:3]
    assert names(get("/v1/works")["data"][0]) == order[:3]


async def test_each_language_has_its_own(get: Get, seed: "Seeder") -> None:
    """The list is about the text that is shown."""
    dutch = known("n1", "n2", "n3", "n4")
    await seed.toy(
        law(unapplied_effects=dutch, published_on="2026-12-11"),
        law(
            version="A@1.en",
            language="en",
            articles=ENGLISH,
            unapplied_effects=known("x1"),
            published_on="2026-12-11",
        ),
        law("B", unapplied_effects=known("b1")),
    )
    work_id = await seed.work_id("A")
    work = f"/v1/works/{work_id}"
    for path, params in (
        (work, {}),
        (f"{work}/versions", {}),
        (f"{work}/provisions/art1", {}),
        (f"{work}/diff", {"from": "2026-06-01"}),
    ):
        english = get(path, lang="en", **params)
        assert (names(english), english["unapplied_effects_total"]) == (["x1"], 1), path
        in_dutch = get(path, lang="nl", **params)
        assert names(in_dutch)[:3] == ["n4", "n3", "n2"], path
        assert in_dutch["unapplied_effects_total"] == 4, path

    # The versions of every language: the newest three of each, and the number of all.
    both = get(f"{work}/versions")
    assert names(both) == ["x1", "n4", "n3", "n2"]
    assert [effect["language"] for effect in both["unapplied_effects"]] == ["en", *["nl"] * 3]
    assert both["unapplied_effects_total"] == 5

    # A page can have one law in two languages.
    page = get("/v1/publications", date="2026-12-11")["data"]
    assert {
        item["version"]["language"]: (names(item), item["unapplied_effects_total"]) for item in page
    } == {"nl": (["n4", "n3", "n2"], 4), "en": (["x1"], 1)}
    (hit,) = get("/v1/search", q="tenancy", lang="en")["data"]
    assert (names(hit), hit["unapplied_effects_total"]) == (["x1"], 1)
    hits = get("/v1/search", q="huurovereenkomst")["data"]
    assert {hit["work"]["native_id"]: names(hit) for hit in hits} == {
        "A": ["n4", "n3", "n2"],
        "B": ["b1"],
    }


async def test_a_new_list_shows_at_once_and_is_no_news(get: Get, seed: "Seeder") -> None:
    await seed.toy(law(unapplied_effects=known("e1", "e2")), retrieved_at=seen(14))
    news = [event["id"] for event in get("/v1/changes")["data"]]
    await seed.toy(law(unapplied_effects=known("e2", "e3")), retrieved_at=seen(15))
    whole = get(f"/v1/works/{await seed.work_id('A')}")
    assert (names(whole), whole["unapplied_effects_total"]) == (["e3", "e2"], 2)
    assert [event["id"] for event in get("/v1/changes")["data"]] == news


def test_the_reference_tells_a_customer_what_the_list_is() -> None:
    """It is the list of today with every version, and no word of it is a name of ours."""
    schemas = create_app(Settings(_env_file=None)).openapi()["components"]["schemas"]
    fields = {
        f"{name}.{field}": text["description"]
        for name, schema in schemas.items()
        for field, text in schema.get("properties", {}).items()
        if field.startswith("unapplied_effects")
    }
    assert len(fields) == 12  # the list and its number, in six answers
    for name, said in fields.items():
        if not name.endswith("_total"):
            assert "It is the list of today, also with an older version." in said, name
    for name in ("UnappliedEffect", "InForceDate"):
        fields |= {f: text["description"] for f, text in schemas[name]["properties"].items()}
        fields[name] = schemas[name]["description"]
    for name, said in fields.items():
        assert not re.search(r"\b[FWM]\d+\b|docs/|§", said), name
    assert fields["requires_applied"] == (
        "Whether the source will put the amendment in the text. Null when it does not say."
    )


async def test_a_page_reads_them_in_one_query(
    get: Get, seed: "Seeder", api_engine: AsyncEngine
) -> None:
    await seed.toy(
        *(law(f"L{number:02}", unapplied_effects=known("e1", "e2")) for number in range(12))
    )

    @contextmanager
    def reads() -> Iterator[list[str]]:
        found: list[str] = []

        def note(*args: Any) -> None:
            if "unapplied_effect" in args[2]:
                found.append(args[2])

        event.listen(api_engine.sync_engine, "before_cursor_execute", note)
        try:
            yield found
        finally:
            event.remove(api_engine.sync_engine, "before_cursor_execute", note)

    for path, params in (("/v1/works", {}), ("/v1/search", {"q": "huurovereenkomst"})):
        with reads() as found:
            page = get(path, limit=12, **params)["data"]
        assert [item["unapplied_effects_total"] for item in page] == [2] * 12, path
        assert len(found) == 1, path

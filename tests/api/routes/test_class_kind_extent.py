"""What a text is and where it applies: `class`, `kind`, `extent` and the source's own date, in
the answers and as filters (docs/specs/270101-law-rules-and-guidance.md)."""

from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.collectors.classes import class_of, has_class
from lawc.collectors.registry import RegisteredSource, Registry
from lawc.db.models import Source, Work
from lawc.runs.service import ensure_source
from lawc.vocabulary import DocumentClass

if TYPE_CHECKING:
    from tests.api.conftest import FrozenClock
    from tests.api.routes.conftest import ExpectProblem, Seeder

pytestmark = pytest.mark.usefixtures("rulebook")

NORTH, SOUTH = "XX-N", "XX-S"
RENT = (("1", None, "De huur is schriftelijk."), ("2", None, "De huur kan mondeling zijn."))

Get = Callable[..., dict[str, Any]]


@pytest.fixture
def get(client: TestClient, headers: dict[str, str]) -> Get:
    """`get(path, **parameters)`: the body of a 200."""

    def read(path: str, **params: Any) -> dict[str, Any]:
        response = client.get(path, params=params, headers=headers)
        assert response.status_code == 200, (path, params, response.text)
        body: dict[str, Any] = response.json()
        return body

    return read


def _named(page: dict[str, Any]) -> list[str]:
    return [item["work"]["native_id"] for item in page["data"]]


def _objects(body: Any) -> Iterator[dict[str, Any]]:
    """Every object in an answer, however deep."""
    if isinstance(body, dict):
        yield body
        for value in body.values():
            yield from _objects(value)
    elif isinstance(body, list):
        for value in body:
            yield from _objects(value)


# --- class ---------------------------------------------------------------------------- #


async def test_every_answer_gives_the_class_of_its_works_under_that_name(
    get: Get, seed: "Seeder"
) -> None:
    await seed.toy({"native_id": "M", "type": "manual", "articles": RENT})
    await seed.toy(
        {
            "native_id": "M",
            "type": "manual",
            "version": "M@2",
            "valid_from": "2026-07-01",
            "articles": (("1", None, "De huur is altijd schriftelijk."), RENT[1]),
        }
    )
    await seed.mark("M@2", published_on=date(2026, 7, 1))
    work = await seed.work_id("M")
    for path, params in (
        ("/v1/resolve", {"id": "M"}),
        ("/v1/works", {}),
        (f"/v1/works/{work}", {}),
        (f"/v1/works/{work}/versions", {}),
        (f"/v1/works/{work}/provisions/art1", {}),
        (f"/v1/works/{work}/diff", {"from": "2026-03-01"}),
        ("/v1/changes", {}),
        ("/v1/publications", {"date": "2026-07-01"}),
        ("/v1/search", {"q": "huur"}),
    ):
        found = list(_objects(get(path, **params)))
        works = [item for item in found if item.get("url") == f"/v1/works/{work}"]
        assert works and {item["class"] for item in works} == {"guidance"}, path
        assert not [item for item in found if "class_" in item], path


async def test_the_sources_of_today_and_a_type_without_a_class(get: Get, seed: "Seeder") -> None:
    await seed.golden("nl_bwb", "grondwet", "closed_later")
    await seed.golden("nl_op", "stb_decree", "kst_motion")
    await seed.toy({"native_id": "NEW", "type": "besluit"})
    assert [(w["work"]["type"], w["work"]["class"]) for w in get("/v1/works")["data"]] == [
        ("wet", "legislation"),
        ("zbo", "regulator_rules"),
        ("staatsblad", "legislation"),
        ("kamerstuk", "publication"),
        ("besluit", None),
    ]


@pytest.fixture
async def of_each_class(seed: "Seeder") -> None:
    """One document of each class and one without, each with the word `huur`."""
    for native_id, kind in (
        ("ACT", "act"),
        ("RULES", "chapter"),
        ("MANUAL", "manual"),
        ("PAPER", "gazette_publication"),
        ("UNKNOWN", "besluit"),
    ):
        await seed.toy({"native_id": native_id, "type": kind, "articles": RENT[:1]})
        await seed.mark(f"{native_id}@1", published_on=date(2026, 7, 1))


CLASSES = {
    "legislation": ["ACT"],
    "regulator_rules": ["RULES"],
    "guidance": ["MANUAL"],
    "publication": ["PAPER"],
}


@pytest.mark.usefixtures("of_each_class")
async def test_works_of_one_class(get: Get) -> None:
    assert {name: _named(get("/v1/works", **{"class": name})) for name in CLASSES} == CLASSES


@pytest.mark.usefixtures("of_each_class")
async def test_search_in_one_class(get: Get) -> None:
    assert len(get("/v1/search", q="huur")["data"]) == 5
    found = {name: _named(get("/v1/search", q="huur", **{"class": name})) for name in CLASSES}
    assert found == CLASSES


@pytest.mark.usefixtures("of_each_class")
async def test_changes_of_one_class(get: Get) -> None:
    assert {name: _named(get("/v1/changes", **{"class": name})) for name in CLASSES} == CLASSES


@pytest.mark.usefixtures("of_each_class")
async def test_publications_of_one_class(get: Get) -> None:
    day = {"date": "2026-07-01"}
    assert len(get("/v1/publications", **day)["data"]) == 5
    found = {name: _named(get("/v1/publications", **day, **{"class": name})) for name in CLASSES}
    assert found == CLASSES


async def test_the_class_in_an_answer_and_the_class_filter_agree(
    sources: dict[str, RegisteredSource],
    seed: "Seeder",
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    """One rule, written in Python for a row and in SQL for a filter."""
    labels: list[dict[str, Any]] = [{}]
    for first, *rest in (("sector",), ("document_types", "OVERHEIDop.Rubriek")):
        for value in ("3", "C", "", None, "algemeen verbindend voorschrift (x)", "Algemeen"):
            nested = {rest[0]: value} if rest else value
            labels += [{first: nested}, {first: "not an object"}, {first: None}]
    registry = Registry(sources.values())
    async with sessions.begin() as session:
        for source in registry:
            source_id = await ensure_source(seed.env, source)
            session.add_all(
                Work(
                    source_id=source_id,
                    jurisdiction="XX",
                    native_id=f"{kind} {number}",
                    type=kind,
                    source_metadata=metadata,
                )
                for kind in (*source.config.classes, "a later type")
                for number, metadata in enumerate(labels)
            )
    async with sessions() as session:
        rows = (await session.execute(select(Work, Source.key).join(Source))).all()
        by_row = {
            work.id: class_of(registry.get(key).config, work.type, work.source_metadata)
            for work, key in rows
        }
        assert {*DocumentClass, None} == set(by_row.values())
        for wanted in DocumentClass:
            by_filter = set(
                await session.scalars(select(Work.id).where(has_class(registry, wanted)))
            )
            assert by_filter == {id for id, found in by_row.items() if found is wanted}, wanted


# --- kind, extent and the source's date, in the answers --------------------------------- #


@pytest.fixture
async def chapter(seed: "Seeder") -> int:
    """A chapter with a rule and guidance side by side, and its work's id."""
    await seed.toy({"native_id": "C4", "type": "chapter", "articles": RENT})
    await seed.mark(
        "C4@1",
        extent=[NORTH, SOUTH],
        source_changed_on=date(2026, 11, 30),
        page_url="https://rules.example.test/c4",
        provisions={
            "art1": {"kind": "rule", "source_changed_on": date(2018, 1, 3)},
            "art2": {"kind": "guidance", "extent": [NORTH], "state": "not_in_force"},
        },
    )
    return await seed.work_id("C4")


async def test_a_rule_and_guidance_in_one_chapter_differ(get: Get, chapter: int) -> None:
    answer = get(f"/v1/works/{chapter}")
    marks = ("path", "kind", "extent", "source_changed_on", "state")
    assert [{name: item[name] for name in marks} for item in answer["provisions"]] == [
        {
            "path": "art1",
            "kind": "rule",
            "extent": None,
            "source_changed_on": "2018-01-03",
            "state": None,
        },
        {
            "path": "art2",
            "kind": "guidance",
            "extent": [NORTH],
            "source_changed_on": None,
            "state": "not_in_force",
        },
    ]
    alone = get(f"/v1/works/{chapter}/provisions/art2")
    assert alone["provision"] == answer["provisions"][1]


async def test_a_version_says_where_it_applies_and_when_its_source_changed_it(
    get: Get, chapter: int
) -> None:
    [listed] = get(f"/v1/works/{chapter}/versions")["data"]
    assert {
        name: listed[name]
        for name in ("extent", "source_changed_on", "state", "state_since", "page_url")
    } == {
        "extent": [NORTH, SOUTH],
        "source_changed_on": "2026-11-30",
        "state": None,
        "state_since": None,
        "page_url": "https://rules.example.test/c4",
    }
    assert get(f"/v1/works/{chapter}")["version"] == listed


async def test_a_hit_says_what_its_provision_is_and_that_it_is_not_in_force(
    get: Get, chapter: int
) -> None:
    hits = {hit["provision"]["path"]: hit for hit in get("/v1/search", q="huur")["data"]}
    assert hits["art1"]["provision"] == {
        "path": "art1",
        "number": "1",
        "heading": None,
        "kind": "rule",
        "extent": None,
        "state": None,
    }
    assert hits["art2"]["provision"] == {
        "path": "art2",
        "number": "2",
        "heading": None,
        "kind": "guidance",
        "extent": [NORTH],
        "state": "not_in_force",
    }


# --- the filters on kind and extent ----------------------------------------------------- #


@pytest.fixture
async def rules(seed: "Seeder", chapter: int) -> None:
    """Beside `C4`: a chapter with only guidance that applies in the south, and one of which the
    source says nothing."""
    await seed.toy(
        {"native_id": "G", "type": "chapter", "articles": RENT[:1]},
        {"native_id": "NOTHING", "type": "chapter", "articles": RENT[:1]},
    )
    await seed.mark("G@1", extent=[SOUTH], provisions={"art1": {"kind": "guidance"}})


def _where(page: dict[str, Any]) -> list[tuple[str, str]]:
    return sorted((hit["work"]["native_id"], hit["provision"]["path"]) for hit in page["data"])


@pytest.mark.usefixtures("rules")
async def test_search_by_kind(get: Get) -> None:
    assert len(get("/v1/search", q="huur")["data"]) == 4
    assert _where(get("/v1/search", q="huur", kind="rule")) == [("C4", "art1")]
    assert _where(get("/v1/search", q="huur", kind="guidance")) == [("C4", "art2"), ("G", "art1")]
    assert _where(get("/v1/search", q="huur", kind="other")) == []


@pytest.mark.usefixtures("rules")
async def test_in_search_a_provisions_own_extent_goes_before_its_versions(get: Get) -> None:
    # art2 of C4 applies in the north only, though its chapter applies in both.
    assert _where(get("/v1/search", q="huur", extent=SOUTH)) == [("C4", "art1"), ("G", "art1")]
    assert _where(get("/v1/search", q="huur", extent=NORTH)) == [("C4", "art1"), ("C4", "art2")]
    assert _where(get("/v1/search", q="huur", extent=SOUTH, kind="rule")) == [("C4", "art1")]


@pytest.mark.usefixtures("rules")
async def test_works_by_kind(get: Get) -> None:
    assert _named(get("/v1/works")) == ["C4", "G", "NOTHING"]
    assert _named(get("/v1/works", kind="rule")) == ["C4"]
    assert _named(get("/v1/works", kind="guidance")) == ["C4", "G"]
    # A kind that no source gives.
    assert _named(get("/v1/works", kind="other")) == []


@pytest.mark.usefixtures("rules")
async def test_works_by_extent(get: Get, seed: "Seeder") -> None:
    assert _named(get("/v1/works", extent=NORTH)) == ["C4"]
    assert _named(get("/v1/works", extent=SOUTH)) == ["C4", "G"]
    # Its version says nothing, and one of its provisions does.
    await seed.mark("NOTHING@1", provisions={"art1": {"extent": [NORTH]}})
    assert _named(get("/v1/works", extent=NORTH)) == ["C4", "NOTHING"]


@pytest.mark.usefixtures("rules")
async def test_kind_and_extent_together_ask_for_one_provision_with_both(get: Get) -> None:
    assert _named(get("/v1/works", kind="guidance", extent=SOUTH)) == ["G"]
    assert _named(get("/v1/works", kind="guidance", extent=NORTH)) == ["C4"]


async def test_works_look_at_the_version_in_force(get: Get, seed: "Seeder") -> None:
    """Both versions are open-ended, as of a source that closes the older one late."""
    await seed.toy({"native_id": "W", "type": "chapter", "articles": RENT[:1]})
    await seed.toy(
        {"native_id": "W", "type": "chapter", "version": "W@2", "valid_from": "2026-07-01"}
    )
    await seed.mark("W@1", extent=[NORTH], provisions={"art1": {"kind": "rule"}})
    await seed.mark("W@2", extent=[SOUTH], provisions={"art1": {"kind": "guidance"}})
    before = {"in_force_on": "2026-03-01"}
    after = {"in_force_on": "2026-08-01"}
    for params, now, then in (
        ({"kind": "rule"}, [], ["W"]),
        ({"kind": "guidance"}, ["W"], []),
        ({"extent": NORTH}, [], ["W"]),
        ({"extent": SOUTH}, ["W"], []),
    ):
        assert _named(get("/v1/works", **params)) == now, params
        assert _named(get("/v1/works", **params, **after)) == now, params
        assert _named(get("/v1/works", **params, **before)) == then, params


async def test_in_force_is_by_the_day_of_the_works_own_jurisdiction(
    get: Get, seed: "Seeder", clock: "FrozenClock"
) -> None:
    """At 22:30 UTC a new version is in force in Amsterdam, and not yet in a country on UTC."""
    await seed.golden("nl_bwb", "grondwet")
    await seed.toy({"native_id": "W", "type": "chapter", "articles": RENT[:1]})
    await seed.toy(
        {"native_id": "W", "type": "chapter", "version": "W@2", "valid_from": "2026-07-01"}
    )
    await seed.mark("W@1", provisions={"art1": {"kind": "rule"}})
    await seed.mark("W@2", provisions={"art1": {"kind": "guidance"}})
    clock.now = datetime(2026, 6, 30, 22, 30, tzinfo=UTC)
    assert _named(get("/v1/works", kind="rule")) == ["W"]
    assert _named(get("/v1/works", kind="guidance")) == []
    clock.now = datetime(2026, 7, 1, 0, 30, tzinfo=UTC)
    assert _named(get("/v1/works", kind="rule")) == []
    assert _named(get("/v1/works", kind="guidance")) == ["W"]


async def test_a_work_is_listed_by_the_version_that_matched(get: Get, seed: "Seeder") -> None:
    """Without these filters it is listed by its English version."""
    await seed.toy(
        {"native_id": "L", "type": "chapter", "version": "L@en", "language": "en"},
        {"native_id": "L", "type": "chapter", "version": "L@nl"},
    )
    await seed.mark("L@nl", state="no_longer_current", extent=[NORTH])
    [item] = get("/v1/works")["data"]
    assert item["version"]["language"] == "en"
    for params in ({"extent": NORTH}, {"state": "no_longer_current"}):
        [item] = get("/v1/works", **params)["data"]
        assert item["version"]["language"] == "nl", params
        assert _named(get("/v1/works", lang="en", **params)) == [], params


async def test_works_read_provisions_only_of_sources_that_declare_the_value(
    get: Get, seed: "Seeder", sources: dict[str, RegisteredSource]
) -> None:
    """Millions of provisions are from sources without any of this: none of them is read."""
    await seed.golden("nl_bwb", "grondwet")
    path = "/Hoofdstuk1/Artikel1"
    version = get("/v1/works")["data"][0]["version"]["native_id"]
    await seed.mark(version, provisions={path: {"kind": "rule", "extent": [NORTH]}})
    assert not sources["nl_bwb"].config.provision_kinds and not sources["nl_bwb"].config.extents
    assert _named(get("/v1/works", kind="rule")) == []
    assert _named(get("/v1/works", extent=NORTH)) == []


async def test_the_feed_goes_on_when_the_package_of_a_source_is_gone(
    headers: dict[str, str],
    seed: "Seeder",
    sources: dict[str, RegisteredSource],
    make_app: Callable[..., FastAPI],
) -> None:
    """Nothing knows the class of its documents any more, and its events stay."""
    await seed.toy({"native_id": "M", "type": "manual"})
    await seed.toy(seed.withdrawal("M"))
    del sources["toy_source"]
    client = TestClient(make_app())
    response = client.get("/v1/changes", headers=headers)
    assert response.status_code == 200, response.text
    [event] = response.json()["data"]
    assert (event["kind"], event["work"]["source"]) == ("withdrawn", "toy_source")
    assert event["work"]["class"] is None
    response = client.get("/v1/changes", params={"class": "guidance"}, headers=headers)
    assert (response.status_code, response.json()["data"]) == (200, [])


@pytest.mark.usefixtures("of_each_class")
@pytest.mark.parametrize(
    ("path", "params"),
    [
        ("/v1/works", {}),
        ("/v1/search", {"q": "huur"}),
        ("/v1/changes", {}),
        ("/v1/publications", {"date": "2026-07-01"}),
    ],
)
async def test_an_unknown_class_is_a_422_that_names_the_known_ones(
    client: TestClient,
    headers: dict[str, str],
    expect_problem: "ExpectProblem",
    path: str,
    params: dict[str, str],
) -> None:
    response = client.get(path, params={**params, "class": "law"}, headers=headers)
    body = expect_problem(response, 422, "invalid-request")
    assert body["errors"][0]["location"] == "query.class"
    assert all(name in body["detail"] for name in DocumentClass)


@pytest.mark.parametrize("path", ["/v1/works", "/v1/search?q=huur"])
@pytest.mark.parametrize(
    ("name", "known"),
    [("kind", ["rule", "guidance", "evidential_provision", "other"]), ("extent", [NORTH, SOUTH])],
)
async def test_an_unknown_kind_or_extent_is_a_422_that_names_the_known_ones(
    client: TestClient,
    headers: dict[str, str],
    expect_problem: "ExpectProblem",
    path: str,
    name: str,
    known: list[str],
) -> None:
    url = f"{path}{'&' if '?' in path else '?'}{name}=nope"
    body = expect_problem(client.get(url, headers=headers), 422, "invalid-request")
    assert body["errors"][0]["location"] == f"query.{name}"
    assert all(value in body["detail"] for value in known)


@pytest.mark.usefixtures("of_each_class")
async def test_a_class_finds_nothing_of_a_source_that_clients_cannot_see(
    headers: dict[str, str],
    sources: dict[str, RegisteredSource],
    make_app: Callable[..., FastAPI],
) -> None:
    hidden = sources["toy_source"].config.model_copy(update={"collect_only": True})
    for shown in (True, False):
        if not shown:
            sources["toy_source"] = replace(sources["toy_source"], config=hidden)
        client = TestClient(make_app())
        for path, params in (
            ("/v1/works", {}),
            ("/v1/search", {"q": "huur"}),
            ("/v1/changes", {}),
            ("/v1/publications", {"date": "2026-07-01"}),
        ):
            response = client.get(path, params={**params, "class": "guidance"}, headers=headers)
            assert response.status_code == 200, response.text
            assert bool(response.json()["data"]) is shown, path


async def test_an_extent_of_a_source_that_clients_cannot_see_is_unknown(
    headers: dict[str, str],
    expect_problem: "ExpectProblem",
    sources: dict[str, RegisteredSource],
    make_app: Callable[..., FastAPI],
) -> None:
    hidden = sources["toy_source"].config.model_copy(update={"collect_only": True})
    sources["toy_source"] = replace(sources["toy_source"], config=hidden)
    client = TestClient(make_app())
    response = client.get("/v1/works", params={"extent": NORTH}, headers=headers)
    assert "none" in expect_problem(response, 422, "invalid-request")["detail"]


async def test_the_filters_of_before_list_a_work_by_its_version_of_today(
    get: Get, seed: "Seeder"
) -> None:
    """Also when an older version is the one with the word in its title."""
    await seed.toy({"native_id": "T", "type": "act", "title": "Oude huurwet"})
    await seed.toy(
        {
            "native_id": "T",
            "type": "act",
            "title": "Nieuwe huurwet",
            "version": "T@2",
            "valid_from": "2026-07-01",
        }
    )
    [item] = get("/v1/works", q="oude")["data"]
    assert item["version"]["title"] == "Nieuwe huurwet"


async def test_the_sources_name_their_parts_of_the_country(get: Get) -> None:
    extents = {source["key"]: source["extents"] for source in get("/v1/sources")["data"]}
    assert extents == {
        "nl_bwb": [],
        "nl_op": [],
        "toy_source": [
            {"code": SOUTH, "name": "The south"},
            {"code": NORTH, "name": "The north"},
        ],
    }

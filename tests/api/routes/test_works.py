"""Works: resolve, the list, a work as of a date, its versions and one provision (W14).

Real data: BWB golden fixtures published through the pipeline. Synthetic toy documents
only where the fixtures lack a case (a withdrawal, several languages, an effect).
"""

from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from lawc.api.errors import ProblemError
from lawc.api.routes import works
from lawc.api.schemas.common import UnappliedEffect as EffectOut
from lawc.db.models import UnappliedEffect
from lawc.db.repository import Repository
from lawc.db.session import create_session_factory
from lawc.pipeline import takedown

if TYPE_CHECKING:
    from tests.api.conftest import FrozenClock
    from tests.api.routes.conftest import ExpectProblem, Seeder

REGULATION = ("regulation_v0", "regulation_v1", "regulation_latest")
V1 = "BWBR0039792_2026-08-11_1"
LATEST = "BWBR0039792_2026-12-05_0"


def _article(body: dict[str, Any], path: str) -> dict[str, Any]:
    found: list[dict[str, Any]] = [p for p in body["provisions"] if p["path"] == path]
    [provision] = found
    return provision


# --- acceptance: as_of across a validity boundary ------------------------------------ #


async def test_as_of_across_a_validity_boundary_returns_the_text_valid_on_each_side(
    client: TestClient, headers: dict[str, str], seed: "Seeder", expect_problem: "ExpectProblem"
) -> None:
    """W14 criterion 1, on real BWB data: the regulation's article 1 says "afdeling
    operaties 2" until 2026-12-04 and "afdeling opsporing" from 2026-12-05 (BWB's
    einddatum 2026-12-04 is stored as the exclusive valid_to 2026-12-05)."""
    await seed.golden("nl_bwb", *REGULATION)
    work_id = await seed.work_id("BWBR0039792")

    def read(as_of: str) -> dict[str, Any]:
        response = client.get(f"/v1/works/{work_id}", params={"as_of": as_of}, headers=headers)
        assert response.status_code == 200, response.text
        body: dict[str, Any] = response.json()
        assert body["as_of"] == as_of
        return body

    first_day = read("2026-08-11")
    assert first_day["version"]["native_id"] == V1
    last_day = read("2026-12-04")
    assert last_day["version"]["native_id"] == V1
    assert last_day["version"]["valid_to"] == "2026-12-05"
    assert "afdeling operaties 2" in _article(last_day, "/Artikel1")["text"]
    boundary = read("2026-12-05")
    assert boundary["version"]["native_id"] == LATEST
    text = _article(boundary, "/Artikel1")["text"]
    assert "afdeling opsporing" in text and "operaties" not in text
    assert _article(last_day, "/Artikel2") == _article(boundary, "/Artikel2")
    assert _article(last_day, "/Artikel1")["sha256"] != _article(boundary, "/Artikel1")["sha256"]

    before = client.get(f"/v1/works/{work_id}", params={"as_of": "2026-08-10"}, headers=headers)
    body = expect_problem(before, 404, "no-version-on-date")
    assert "2026-08-10" in body["detail"] and "2026-08-11" in body["detail"]


async def test_one_provision_as_of_each_side_of_the_boundary(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    await seed.golden("nl_bwb", *REGULATION)
    work_id = await seed.work_id("BWBR0039792")
    url = f"/v1/works/{work_id}/provisions/Artikel1"
    before = client.get(url, params={"as_of": "2026-12-04"}, headers=headers).json()
    after = client.get(url, params={"as_of": "2026-12-05"}, headers=headers).json()
    assert before["version"]["native_id"] == V1
    assert "afdeling operaties 2" in before["provision"]["text"]
    assert after["version"]["native_id"] == LATEST
    assert "afdeling opsporing" in after["provision"]["text"]
    assert after["provision"]["path"] == "/Artikel1"
    assert after["provision"]["number"] == "1"
    assert after["provision"]["heading"] == "Begripsomschrijving"
    assert after["work"]["native_id"] == "BWBR0039792"
    assert after["unapplied_effects"] == []


async def test_as_of_defaults_to_today_in_the_works_jurisdiction(
    client: TestClient, headers: dict[str, str], seed: "Seeder", clock: "FrozenClock"
) -> None:
    """At 23:30 UTC on 2026-12-04 it is already 2026-12-05 in Amsterdam, where the new
    version takes effect: a Dutch law follows local midnight, not UTC's."""
    await seed.golden("nl_bwb", *REGULATION)
    work_id = await seed.work_id("BWBR0039792")
    clock.now = datetime(2026, 12, 4, 23, 30, tzinfo=UTC)
    body = client.get(f"/v1/works/{work_id}", headers=headers).json()
    assert body["as_of"] == "2026-12-05"
    assert body["version"]["native_id"] == LATEST
    clock.now = datetime(2026, 12, 4, 22, 30, tzinfo=UTC)  # 23:30 in Amsterdam
    body = client.get(f"/v1/works/{work_id}", headers=headers).json()
    assert body["as_of"] == "2026-12-04"
    assert body["version"]["native_id"] == V1


# --- a work's document ------------------------------------------------------------------ #


async def test_a_works_document_carries_the_work_version_provisions_and_provenance(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    await seed.golden("nl_bwb", *REGULATION)
    work_id = await seed.work_id("BWBR0039792")
    response = client.get(f"/v1/works/{work_id}", params={"as_of": "2026-12-14"}, headers=headers)
    assert response.status_code == 200
    body = response.json()
    assert body["work"] == {
        "id": work_id,
        "source": "nl_bwb",
        "jurisdiction": "NL",
        "class": "legislation",
        "type": "ministeriele-regeling",
        "native_id": "BWBR0039792",
        "identifiers": [
            {"scheme": "bwb", "value": "BWBR0039792"},
            {"scheme": "juriconnect", "value": "jci1.3:c:BWBR0039792"},
        ],
        "languages": ["nl"],
        "url": f"/v1/works/{work_id}",
    }
    assert body["language"] == "nl"
    version = body["version"]
    assert version == {
        "id": version["id"],
        "native_id": LATEST,
        "language": "nl",
        "title": "Regeling vergoedingen militairen DSI",
        "valid_from": "2026-12-05",
        "valid_to": None,
        "efficacy_from": None,
        "efficacy_to": None,
        "published_on": None,
        "gazette_ref": None,
        "observed_at": "2026-12-14T15:24:43Z",
        "source_declared": True,
        "extent": None,
        "source_changed_on": None,
        "state": None,
        "state_since": None,
        "page_url": None,
        "provenance": {
            "source": "nl_bwb",
            "source_url": "https://repository.officiele-overheidspublicaties.nl/bwb/"
            "BWBR0039792/2026-12-05_0/xml/BWBR0039792_2026-12-05_0.xml",
            "retrieved_at": "2026-12-14T15:24:43Z",
            "sha256": "490e35a1d39388307bf7cd62488feb76a32e6dddc69a15c84546a288817f8523",
            "licence": version["provenance"]["licence"],
            "attribution": version["provenance"]["attribution"],
            "authoritative": False,
            "authentic_url": None,
            "integrity": "none",
        },
    }
    assert version["provenance"]["licence"]["name"]
    assert [p["path"] for p in body["provisions"]] == [
        "/Aanhef",
        *(f"/Artikel{n}" for n in range(1, 8)),
    ]
    first = body["provisions"][0]
    assert {name: value for name, value in first.items() if name not in ("text", "sha256")} == {
        "path": "/Aanhef",
        "number": None,
        "heading": None,
        "deleted_by": None,
        "kind": None,
        "extent": None,
        "source_changed_on": None,
        "state": None,
    }
    assert first["text"] and len(first["sha256"]) == 64
    assert body["unapplied_effects"] == []


async def test_lang_picks_the_language_and_english_is_the_default_among_several(
    client: TestClient, headers: dict[str, str], seed: "Seeder", expect_problem: "ExpectProblem"
) -> None:
    """Synthetic: the toy work in Dutch and English (BWB has one language only)."""
    articles = (("1", None, "Dit is de tekst."),)
    await seed.toy(
        {"native_id": "MULTI", "language": "nl", "version": "MULTI@nl", "articles": articles},
        {"native_id": "MULTI", "language": "en", "version": "MULTI@en", "title": "Act MULTI"},
    )
    work_id = await seed.work_id("MULTI")
    url = f"/v1/works/{work_id}"
    default = client.get(url, headers=headers).json()
    assert default["language"] == "en"
    assert default["version"]["title"] == "Act MULTI"
    assert default["work"]["languages"] == ["en", "nl"]
    dutch = client.get(url, params={"lang": "NL"}, headers=headers).json()
    assert dutch["language"] == "nl"
    assert dutch["provisions"][0]["text"] == "Dit is de tekst."
    missing = client.get(url, params={"lang": "fr"}, headers=headers)
    body = expect_problem(missing, 404, "no-version-on-date")
    assert "en, nl" in body["detail"]
    bad = client.get(url, params={"lang": "dutch"}, headers=headers)
    expect_problem(bad, 422, "invalid-request")


async def test_an_unknown_work_is_a_404_that_points_at_resolve(
    client: TestClient, headers: dict[str, str], expect_problem: "ExpectProblem"
) -> None:
    for path in ("/v1/works/999", "/v1/works/999/versions", "/v1/works/999/provisions/x"):
        body = expect_problem(client.get(path, headers=headers), 404, "unknown-work")
        assert "/v1/resolve" in body["detail"]
    body = expect_problem(
        client.get("/v1/works/999/diff", params={"from": "2026-01-01"}, headers=headers),
        404,
        "unknown-work",
    )
    not_a_number = client.get("/v1/works/BWBR0001840", headers=headers)
    expect_problem(not_a_number, 422, "invalid-request")
    too_big = client.get(f"/v1/works/{2**63}", headers=headers)
    expect_problem(too_big, 422, "invalid-request")


# --- acceptance: a tombstoned work is a 410 ------------------------------------------- #


async def test_a_withdrawn_work_is_a_410_problem_on_every_path(
    client: TestClient, headers: dict[str, str], seed: "Seeder", expect_problem: "ExpectProblem"
) -> None:
    """W14 criterion 2: the source withdraws the work (through the pipeline); every path
    under /v1/works/{id}, and resolve, answer 410 with a problem body, not 404."""
    await seed.toy({"native_id": "GONE", "aliases": {"celex": "32026R0001"}})
    work_id = await seed.work_id("GONE")
    assert client.get(f"/v1/works/{work_id}", headers=headers).status_code == 200
    await seed.toy(seed.withdrawal("GONE"))

    paths = [
        f"/v1/works/{work_id}",
        f"/v1/works/{work_id}/versions",
        f"/v1/works/{work_id}/provisions/art1",
        f"/v1/works/{work_id}/diff?from=2026-01-01",
        "/v1/resolve?id=GONE",
        "/v1/resolve?id=32026R0001&scheme=celex",
    ]
    for path in paths:
        body = expect_problem(client.get(path, headers=headers), 410, "work-withdrawn")
        assert body["title"] == "Work withdrawn"
        assert body["work_id"] == work_id
        assert body["reason"] == "source_withdrawn"
        assert body["withdrawn_at"]
        assert "withdrawn" in body["detail"]
        assert "/v1/changes" in body["detail"]
    page = client.get("/problems/work-withdrawn").text
    assert "410" in page


async def test_a_taken_down_work_says_so(
    client: TestClient,
    headers: dict[str, str],
    seed: "Seeder",
    sessions: async_sessionmaker[AsyncSession],
    expect_problem: "ExpectProblem",
) -> None:
    await seed.toy({"native_id": "TAKEN"})
    work_id = await seed.work_id("TAKEN")
    async with sessions.begin() as session:
        assert await takedown(session, work_id=work_id, note="ticket 4711")
    response = client.get(f"/v1/works/{work_id}", headers=headers)
    body = expect_problem(response, 410, "work-withdrawn")
    assert body["reason"] == "takedown"
    assert "taken down" in body["detail"]
    assert "4711" not in response.text  # the operator's note stays internal


async def test_a_withdrawn_version_is_skipped_and_the_rest_still_served(
    client: TestClient, headers: dict[str, str], seed: "Seeder", expect_problem: "ExpectProblem"
) -> None:
    await seed.toy(
        {"native_id": "TWO", "version": "TWO@1", "valid_from": "2026-01-01"},
        {"native_id": "TWO", "version": "TWO@2", "valid_from": "2026-07-01"},
    )
    work_id = await seed.work_id("TWO")
    await seed.toy(seed.withdrawal("TWO", expression_native_id="TWO@2"))
    body = client.get(f"/v1/works/{work_id}", params={"as_of": "2026-08-01"}, headers=headers)
    assert body.status_code == 200
    assert body.json()["version"]["native_id"] == "TWO@1"
    versions = client.get(f"/v1/works/{work_id}/versions", headers=headers).json()
    assert [v["native_id"] for v in versions["data"]] == ["TWO@1"]


# --- versions ------------------------------------------------------------------------- #


async def test_versions_list_every_version_with_its_four_kinds_of_date(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    await seed.golden("nl_bwb", *REGULATION)
    await seed.toy(
        {
            "native_id": "DATES",
            "valid_from": "2030-07-01",
            "efficacy_from": "2030-09-01",
            "published_on": "2026-12-11",
            "gazette": "OJ L 2026/1",
            "authoritative": True,
            "authentic_url": "https://oj.example.test/2026-1.pdf",
        }
    )
    work_id = await seed.work_id("BWBR0039792")
    body = client.get(f"/v1/works/{work_id}/versions", headers=headers).json()
    assert body["work"]["id"] == work_id
    assert [(v["native_id"], v["valid_from"], v["valid_to"]) for v in body["data"]] == [
        ("BWBR0039792_2026-08-11_0", "2026-08-11", "2026-12-05"),
        (V1, "2026-08-11", "2026-12-05"),
        (LATEST, "2026-12-05", None),
    ]
    assert all(v["provenance"]["source"] == "nl_bwb" for v in body["data"])
    assert body["unapplied_effects"] == []

    future = client.get(f"/v1/works/{await seed.work_id('DATES')}/versions", headers=headers)
    [version] = future.json()["data"]
    assert version["valid_from"] == "2030-07-01"
    assert version["efficacy_from"] == "2030-09-01"
    assert version["published_on"] == "2026-12-11"
    assert version["gazette_ref"] == "OJ L 2026/1"
    assert version["observed_at"] == "2026-12-14T09:00:00Z"
    assert version["source_declared"] is True
    assert version["provenance"]["authoritative"] is True
    assert version["provenance"]["authentic_url"] == "https://oj.example.test/2026-1.pdf"


async def test_versions_filter_by_language(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    await seed.toy(
        {"native_id": "L", "language": "nl", "version": "L@nl"},
        {"native_id": "L", "language": "en", "version": "L@en"},
    )
    work_id = await seed.work_id("L")
    every = client.get(f"/v1/works/{work_id}/versions", headers=headers).json()
    assert [v["language"] for v in every["data"]] == ["en", "nl"]
    dutch = client.get(f"/v1/works/{work_id}/versions?lang=nl", headers=headers).json()
    assert [v["native_id"] for v in dutch["data"]] == ["L@nl"]


# --- one provision -------------------------------------------------------------------- #


async def test_a_provision_path_works_with_or_without_its_leading_slash(
    client: TestClient, headers: dict[str, str], seed: "Seeder", expect_problem: "ExpectProblem"
) -> None:
    await seed.golden("nl_bwb", "closed_later")
    work_id = await seed.work_id("BWBR0051895")
    base = f"/v1/works/{work_id}/provisions"
    params = {"as_of": "2026-06-01"}
    without = client.get(f"{base}/Hoofdstuk1/Artikel1", params=params, headers=headers)
    with_slash = client.get(f"{base}//Hoofdstuk1/Artikel1", params=params, headers=headers)
    encoded = client.get(f"{base}/%2FHoofdstuk1%2FArtikel1", params=params, headers=headers)
    assert without.status_code == 200, without.text
    assert without.json() == with_slash.json() == encoded.json()
    assert without.json()["provision"]["path"] == "/Hoofdstuk1/Artikel1"
    assert without.json()["as_of"] == "2026-06-01"

    missing = client.get(f"{base}/Artikel99", params=params, headers=headers)
    body = expect_problem(missing, 404, "unknown-provision")
    assert "Artikel99" in body["detail"]
    # The work's only version ended on 2026-12-05 (exclusive): nothing is valid today.
    today = client.get(f"{base}/Hoofdstuk1/Artikel1", headers=headers)
    expect_problem(today, 404, "no-version-on-date")


# --- resolve -------------------------------------------------------------------------- #


async def test_resolve_finds_a_work_by_native_id_or_alias(
    client: TestClient, headers: dict[str, str], seed: "Seeder", expect_problem: "ExpectProblem"
) -> None:
    await seed.golden("nl_bwb", *REGULATION)
    await seed.golden("nl_bwb", "grondwet")
    work_id = await seed.work_id("BWBR0039792")
    by_native = client.get("/v1/resolve", params={"id": "BWBR0039792"}, headers=headers)
    assert by_native.status_code == 200
    [item] = by_native.json()["data"]
    assert item["work"]["id"] == work_id
    assert item["version"]["native_id"] == LATEST
    assert item["unapplied_effects"] == []
    by_alias = client.get(
        "/v1/resolve",
        params={"id": "jci1.3:c:BWBR0039792", "scheme": "juriconnect"},
        headers=headers,
    )
    assert [i["work"]["id"] for i in by_alias.json()["data"]] == [work_id]
    wrong_scheme = client.get(
        "/v1/resolve", params={"id": "BWBR0039792", "scheme": "celex"}, headers=headers
    )
    expect_problem(wrong_scheme, 404, "unknown-work")
    case = client.get("/v1/resolve", params={"id": "bwbr0039792"}, headers=headers)
    body = expect_problem(case, 404, "unknown-work")
    assert "bwbr0039792" in body["detail"]
    expect_problem(client.get("/v1/resolve", headers=headers), 422, "invalid-request")


# --- the list -------------------------------------------------------------------------- #


async def _seed_list(seed: "Seeder") -> None:
    await seed.golden("nl_bwb", *REGULATION)
    await seed.golden("nl_bwb", "grondwet", "closed_later")
    await seed.toy({"native_id": "TOY1", "title": "Wet op de huurovereenkomst"})


async def test_the_list_pages_by_id_with_an_opaque_cursor(
    client: TestClient, headers: dict[str, str], seed: "Seeder", expect_problem: "ExpectProblem"
) -> None:
    await _seed_list(seed)
    first = client.get("/v1/works", params={"limit": 2}, headers=headers).json()
    assert first["has_more"] is True
    assert isinstance(first["next_cursor"], str)
    assert not first["next_cursor"].isdigit()
    second = client.get(
        "/v1/works", params={"limit": 2, "cursor": first["next_cursor"]}, headers=headers
    ).json()
    assert second["has_more"] is False
    assert second["next_cursor"] is None
    natives = [i["work"]["native_id"] for i in first["data"] + second["data"]]
    assert natives == ["BWBR0039792", "BWBR0001840", "BWBR0051895", "TOY1"]
    ids = [i["work"]["id"] for i in first["data"] + second["data"]]
    assert ids == sorted(ids)

    for bad in ("not-a-cursor", "!!", ""):
        response = client.get("/v1/works", params={"cursor": bad}, headers=headers)
        body = expect_problem(response, 422, "invalid-request")
        assert body["errors"][0]["location"] == "query.cursor"
    for bad_limit in (0, 1001):
        response = client.get("/v1/works", params={"limit": bad_limit}, headers=headers)
        expect_problem(response, 422, "invalid-request")


async def test_the_list_filters(
    client: TestClient, headers: dict[str, str], seed: "Seeder", expect_problem: "ExpectProblem"
) -> None:
    await _seed_list(seed)

    def natives(**params: Any) -> list[str]:
        response = client.get("/v1/works", params=params, headers=headers)
        assert response.status_code == 200, response.text
        return [item["work"]["native_id"] for item in response.json()["data"]]

    assert natives(jurisdiction="nl") == ["BWBR0039792", "BWBR0001840", "BWBR0051895"]
    assert natives(jurisdiction="XX") == ["TOY1"]
    assert natives(source="toy_source") == ["TOY1"]
    assert natives(type="wet") == ["BWBR0001840"]
    assert natives(type="zbo", jurisdiction="NL") == ["BWBR0051895"]
    assert natives(q="grondWET") == ["BWBR0001840"]
    assert natives(q="vergoedingen DSI") == ["BWBR0039792"]
    assert natives(q="DSI grondwet") == []
    assert natives(q="100%_") == []  # wildcards are matched literally
    # closed_later held from 2025-12-05 until 2026-12-05 (exclusive).
    assert natives(in_force_on="2026-12-04", source="nl_bwb") == [
        "BWBR0039792",
        "BWBR0001840",
        "BWBR0051895",
    ]
    assert natives(in_force_on="2026-12-05", source="nl_bwb") == ["BWBR0039792", "BWBR0001840"]
    assert natives(in_force_on="2026-08-10", source="nl_bwb") == ["BWBR0001840", "BWBR0051895"]
    assert natives(lang="en") == []
    assert natives(lang="nl", source="toy_source") == ["TOY1"]

    unknown = client.get("/v1/works", params={"jurisdiction": "ZZ"}, headers=headers)
    body = expect_problem(unknown, 422, "invalid-request")
    assert "NL" in body["detail"] and body["errors"][0]["location"] == "query.jurisdiction"
    unknown = client.get("/v1/works", params={"source": "nope"}, headers=headers)
    body = expect_problem(unknown, 422, "invalid-request")
    assert "nl_bwb" in body["detail"]
    words = " ".join(f"w{n}" for n in range(11))
    expect_problem(
        client.get("/v1/works", params={"q": words}, headers=headers), 422, "invalid-request"
    )


async def test_each_list_item_is_named_by_the_version_valid_today_or_else_the_latest(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    await _seed_list(seed)
    items = {
        item["work"]["native_id"]: item
        for item in client.get("/v1/works", headers=headers).json()["data"]
    }
    assert items["BWBR0039792"]["version"]["native_id"] == LATEST
    # Ended before today: still listed, by its latest version.
    assert items["BWBR0051895"]["version"]["valid_to"] == "2026-12-05"
    assert items["BWBR0001840"]["version"]["title"] == "Grondwet"
    assert items["BWBR0001840"]["version"]["provenance"]["source"] == "nl_bwb"
    on = client.get("/v1/works", params={"in_force_on": "2026-12-04"}, headers=headers).json()
    named = {i["work"]["native_id"]: i["version"]["native_id"] for i in on["data"]}
    assert named["BWBR0039792"] == V1


async def test_withdrawn_works_are_left_out_of_the_list(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    await seed.toy({"native_id": "KEEP"}, {"native_id": "DROP"})
    await seed.toy(seed.withdrawal("DROP"))
    listed = client.get("/v1/works", headers=headers).json()["data"]
    assert [item["work"]["native_id"] for item in listed] == ["KEEP"]


async def test_unapplied_effects_are_read_from_the_table_not_hard_coded(
    client: TestClient,
    headers: dict[str, str],
    seed: "Seeder",
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    """M1's sources declare none; a row in `unapplied_effect` shows up everywhere."""
    outcome = await seed.toy({"native_id": "AMENDED"}, {"native_id": "PLAIN"})
    work_id = await seed.work_id("AMENDED")
    async with sessions.begin() as session:
        session.add(
            UnappliedEffect(
                work_id=work_id,
                language="nl",
                source_ref="e1",
                run_id=outcome.run_id,
                affecting_ref="2027 c. 5",
                affected_provisions="art1",
                effect_type="words substituted",
                in_force_on=date(2027, 1, 1),
                requires_applied=True,
                observed_at=datetime(2026, 12, 14, 9, 0, tzinfo=UTC),
            )
        )
    expected = [
        {
            "affecting": "2027 c. 5",
            "affected_provisions": "art1",
            "effect_type": "words substituted",
            "in_force_on": "2027-01-01",
            "requires_applied": True,
            "version_id": None,
            "observed_at": "2026-12-14T09:00:00Z",
        }
    ]
    paths = [
        f"/v1/works/{work_id}",
        f"/v1/works/{work_id}/versions",
        f"/v1/works/{work_id}/provisions/art1",
        f"/v1/works/{work_id}/diff?from=2026-06-01",
    ]

    def of_before(effects: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Without the fields that came later (`test_unapplied_effects.py`)."""
        return [{name: effect[name] for name in expected[0]} for effect in effects]

    for path in paths:
        body = client.get(path, headers=headers).json()
        assert of_before(body["unapplied_effects"]) == expected, path
    listed = client.get("/v1/works", headers=headers).json()["data"]
    effects = {item["work"]["native_id"]: of_before(item["unapplied_effects"]) for item in listed}
    assert effects == {"AMENDED": expected, "PLAIN": []}


async def test_a_page_of_works_reads_its_unapplied_effects_in_one_query(
    client: TestClient,
    headers: dict[str, str],
    seed: "Seeder",
    sessions: async_sessionmaker[AsyncSession],
    api_engine: AsyncEngine,
) -> None:
    """One query for every work of a page, not one per work: a page of 14 works makes as
    many queries as a page of 2. Its effects are those `Repository.unapplied_effects_of`
    returns for each work: an effect on a withdrawn version is left out, and is not counted."""
    await seed.toy(*({"native_id": f"E{n:02}"} for n in range(13)))
    await seed.toy(
        {"native_id": "TWO", "version": "TWO@1"},
        {"native_id": "TWO", "version": "TWO@2", "valid_from": "2026-07-01"},
    )
    run_id = (await seed.toy(seed.withdrawal("TWO", expression_native_id="TWO@2"))).run_id
    e00, e05, two = [await seed.work_id(native) for native in ("E00", "E05", "TWO")]
    kept, withdrawn = [await seed.expression_id(native) for native in ("TWO@1", "TWO@2")]

    def effect(work_id: int, name: str, expression_id: int | None = None) -> UnappliedEffect:
        return UnappliedEffect(
            work_id=work_id,
            language="nl",
            source_ref=name,
            affecting_ref=name,
            expression_id=expression_id,
            run_id=run_id,
        )

    async with sessions.begin() as session:
        session.add_all([effect(e00, "A"), effect(e05, "B"), effect(e05, "C")])
        session.add_all([effect(two, "D", kept), effect(two, "E", withdrawn)])

    statements: list[str] = []

    def record(*args: Any) -> None:
        statements.append(args[2])

    def page(limit: int) -> tuple[list[dict[str, Any]], int]:
        statements.clear()
        response = client.get("/v1/works", params={"limit": limit}, headers=headers)
        assert response.status_code == 200, response.text
        data: list[dict[str, Any]] = response.json()["data"]
        return data, len(statements)

    event.listen(api_engine.sync_engine, "before_cursor_execute", record)
    try:
        small, few = page(2)
        full, many = page(1000)
    finally:
        event.remove(api_engine.sync_engine, "before_cursor_execute", record)
    assert (len(small), len(full)) == (2, 14)
    assert few == many, (few, many)

    effects = {item["work"]["native_id"]: item["unapplied_effects"] for item in full}
    assert [effect["affecting"] for effect in effects["E05"]] == ["C", "B"]
    assert [(e["affecting"], e["version_id"]) for e in effects["TWO"]] == [("D", kept)]
    totals = {item["work"]["native_id"]: item["unapplied_effects_total"] for item in full}
    assert (totals["E00"], totals["E01"], totals["E05"], totals["TWO"]) == (1, 0, 2, 1)
    async with sessions() as session:
        repository = Repository(session)
        for item in full:
            read_alone = await repository.unapplied_effects_of(item["work"]["id"], "nl")
            assert item["unapplied_effects"] == [
                EffectOut.of(effect).model_dump(mode="json") for effect in read_alone
            ]


async def test_every_read_has_a_statement_timeout_and_a_cancelled_query_is_a_problem(
    make_app: Callable[..., FastAPI], fresh_database_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`read_session` sets the timeout, and no `jit`, for its transaction only, turns a query the
    timeout cancelled into `503 query-timeout`, and lets any other database error through
    (the app answers an unreachable database with its own 503)."""
    # One pooled connection, so the session after the read reuses the read's connection.
    engine = create_async_engine(fresh_database_url, pool_size=1, max_overflow=0)
    context = replace(make_app().state.lawc, session_factory=create_session_factory(engine))
    try:
        async with works.read_session(context) as session:
            assert await session.scalar(text("SHOW statement_timeout")) == "5s"
            assert await session.scalar(text("SHOW transaction_read_only")) == "on"
            assert await session.scalar(text("SHOW jit")) == "off"
        async with context.session_factory() as session:  # not left on the connection
            assert await session.scalar(text("SHOW statement_timeout")) == "0"
            assert await session.scalar(text("SHOW jit")) == "on"
    finally:
        await engine.dispose()
    context = make_app().state.lawc

    monkeypatch.setattr(works, "READ_STATEMENT_TIMEOUT_MS", 100, raising=False)
    with pytest.raises(ProblemError) as raised:
        async with works.read_session(context, hint="Narrow it.") as session:
            await session.execute(select(func.pg_sleep(1)))
    problem = raised.value
    assert (problem.kind.slug, problem.kind.status) == ("query-timeout", 503)
    assert problem.headers == {"Retry-After": "30"}
    assert problem.detail.endswith("Narrow it.")

    other = OperationalError("SELECT 1", {}, Exception("connection lost"))
    with pytest.raises(OperationalError):
        async with works.read_session(context):
            raise other

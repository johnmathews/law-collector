"""What the official gazettes published on a day (W14), from real `nl_op` documents."""

from typing import TYPE_CHECKING, Any

from fastapi.testclient import TestClient

if TYPE_CHECKING:
    from tests.api.routes.conftest import ExpectProblem, Seeder

GAZETTE = ("stb_decree", "kst_motion", "trb_treaty", "kv_tk_questions", "h_tk_opening")


async def test_publications_of_a_day_with_their_gazette_dates(
    client: TestClient, headers: dict[str, str], seed: "Seeder", expect_problem: "ExpectProblem"
) -> None:
    await seed.golden("nl_op", *GAZETTE)
    await seed.golden("nl_bwb", "grondwet")  # a consolidation: never a publication

    def natives(**params: Any) -> list[str]:
        response = client.get("/v1/publications", params=params, headers=headers)
        assert response.status_code == 200, response.text
        return [item["work"]["native_id"] for item in response.json()["data"]]

    assert natives(date="2026-12-11") == ["stb-2026-454", "kst-21501-02-3517", "trb-2026-134"]
    assert natives(date="2026-12-11", type="staatsblad") == ["stb-2026-454"]
    assert natives(date="2026-12-11", source="nl_bwb") == []
    assert natives(date="2026-12-11", jurisdiction="nl", lang="nl") == [
        "stb-2026-454",
        "kst-21501-02-3517",
        "trb-2026-134",
    ]
    assert natives(date="2026-12-03") == ["kv-tk-2026Z27218"]
    assert natives(date="2023-02-22") == []  # the Grondwet's version starts then

    [item] = client.get(
        "/v1/publications", params={"date": "2026-12-11", "type": "staatsblad"}, headers=headers
    ).json()["data"]
    assert item["work"]["source"] == "nl_op"
    version = item["version"]
    assert version["published_on"] == "2026-12-11"
    assert version["gazette_ref"] == "stb-2026-454"
    assert version["provenance"]["authentic_url"] == (
        "https://zoek.officielebekendmakingen.nl/stb-2026-454.html"
    )
    assert item["unapplied_effects"] == []

    expect_problem(client.get("/v1/publications", headers=headers), 422, "invalid-request")
    expect_problem(
        client.get("/v1/publications", params={"date": "2026-13-01"}, headers=headers),
        422,
        "invalid-request",
    )


async def test_publications_page_and_leave_out_withdrawn_items(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    await seed.golden("nl_op", *GAZETTE)
    first = client.get(
        "/v1/publications", params={"date": "2026-12-11", "limit": 2}, headers=headers
    ).json()
    assert first["has_more"] is True
    second = client.get(
        "/v1/publications",
        params={"date": "2026-12-11", "limit": 2, "cursor": first["next_cursor"]},
        headers=headers,
    ).json()
    assert second["has_more"] is False and second["next_cursor"] is None
    names = [i["work"]["native_id"] for i in first["data"] + second["data"]]
    assert names == ["stb-2026-454", "kst-21501-02-3517", "trb-2026-134"]

    await seed.harness("nl_op").publish_items(seed.withdrawal("kst-21501-02-3517"))
    left = client.get("/v1/publications", params={"date": "2026-12-11"}, headers=headers).json()
    assert [i["work"]["native_id"] for i in left["data"]] == ["stb-2026-454", "trb-2026-134"]

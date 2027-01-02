"""The source's mark on a version, `state`: in the answers, as a filter, and as the change that
the feed tells, `state_changed` (docs/specs/270101-law-rules-and-guidance.md)."""

from datetime import date
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient

from lawc.api.schemas.changes import ChangeEvent
from lawc.db.models import ChangeKind

if TYPE_CHECKING:
    from tests.api.routes.conftest import ExpectProblem, Seeder

pytestmark = pytest.mark.usefixtures("rulebook")

ENDED = "no_longer_current"
PAGE = "https://rules.example.test/p"


def _named(client: TestClient, headers: dict[str, str], **params: Any) -> list[str]:
    response = client.get("/v1/works", params=params, headers=headers)
    assert response.status_code == 200, response.text
    return [item["work"]["native_id"] for item in response.json()["data"]]


def _events(client: TestClient, headers: dict[str, str]) -> list[dict[str, Any]]:
    response = client.get("/v1/changes", headers=headers)
    assert response.status_code == 200, response.text
    events: list[dict[str, Any]] = response.json()["data"]
    return events


# --- the text stays ------------------------------------------------------------------- #


async def test_a_text_that_is_no_longer_current_is_served_and_a_withdrawn_one_is_not(
    client: TestClient, headers: dict[str, str], seed: "Seeder", expect_problem: "ExpectProblem"
) -> None:
    await seed.toy({"native_id": "P", "type": "manual"}, {"native_id": "GONE", "type": "manual"})
    await seed.mark("P@1", state=ENDED, state_since=date(2026, 11, 2))
    marked, gone = await seed.work_id("P"), await seed.work_id("GONE")
    await seed.toy(seed.withdrawal("GONE"))

    answer = client.get(f"/v1/works/{marked}", headers=headers)
    assert answer.status_code == 200
    version = answer.json()["version"]
    assert (version["state"], version["state_since"]) == (ENDED, "2026-11-02")
    assert answer.json()["provisions"][0]["text"] == "Deze wet geldt voor iedereen."
    expect_problem(client.get(f"/v1/works/{gone}", headers=headers), 410, "work-withdrawn")


# --- the filter ------------------------------------------------------------------------ #


async def test_works_by_the_state_of_the_version_in_force(
    client: TestClient, headers: dict[str, str], seed: "Seeder", expect_problem: "ExpectProblem"
) -> None:
    await seed.golden("nl_bwb", "grondwet")
    await seed.toy({"native_id": "P", "type": "manual"}, {"native_id": "Q", "type": "manual"})
    await seed.toy(
        {"native_id": "P", "type": "manual", "version": "P@2", "valid_from": "2026-07-01"}
    )
    assert _named(client, headers, state=ENDED) == []
    await seed.mark("P@1", state=ENDED)
    assert _named(client, headers, state=ENDED) == []  # the version in force has no mark
    assert _named(client, headers, state=ENDED, in_force_on="2026-03-01") == ["P"]
    await seed.mark("P@2", state=ENDED)
    assert _named(client, headers, state=ENDED) == ["P"]
    # A source needs to declare nothing for it.
    [law] = client.get("/v1/works", params={"source": "nl_bwb"}, headers=headers).json()["data"]
    await seed.mark(law["version"]["native_id"], state=ENDED)
    assert _named(client, headers, state=ENDED) == ["BWBR0001840", "P"]

    response = client.get("/v1/works", params={"state": "old"}, headers=headers)
    body = expect_problem(response, 422, "invalid-request")
    assert body["errors"][0]["location"] == "query.state" and ENDED in body["detail"]


# --- the event ------------------------------------------------------------------------- #


async def test_a_mark_and_its_end_are_events_with_the_state_before_and_after(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    await seed.toy({"native_id": "P", "type": "manual"})
    await seed.mark("P@1", state=ENDED, state_since=date(2027, 1, 11), page_url=PAGE)
    await seed.event(
        ChangeKind.STATE_CHANGED,
        "P",
        "P@1",
        state=ENDED,
        state_since="2027-01-11",
        state_before=None,
        state_after=ENDED,
    )
    await seed.event(ChangeKind.STATE_CHANGED, "P", "P@1", state_before=ENDED, state_after=None)
    added, marked, back = _events(client, headers)
    version = {
        "id": await seed.expression_id("P@1"),
        "native_id": "P@1",
        "language": "nl",
        "valid_from": "2026-01-01",
        "page_url": PAGE,
    }
    assert (marked["kind"], marked["scope"]) == ("state_changed", "expression")
    assert marked["work"]["class"] == "guidance"
    assert marked["version"] == version | {"state": ENDED, "state_since": "2027-01-11"}
    assert marked["state_change"] == {"before": None, "after": ENDED}
    assert marked["provision"] is None and marked["withdrawal"] is None
    assert marked["previous_version_id"] == marked["version"]["id"]
    assert marked["change_class"] is None and marked["correction"] is False
    assert marked["provenance"]["source"] == "toy_source"
    # The mark is gone, and the event of the day says so, whatever the version has now.
    assert back["version"] == version | {"state": None, "state_since": None}
    assert back["state_change"] == {"before": ENDED, "after": None}
    # An event from before there were states has no word about one.
    assert added["version"] == version | {"state": None, "state_since": None}
    assert added["state_change"] is None


async def test_an_event_says_what_its_provision_was_when_it_was_written(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    """Also of a provision that is gone. An event without the word, as every one of before, has
    null."""
    await seed.toy({"native_id": "C", "type": "chapter"})
    for kind, details in (
        (ChangeKind.ADDED, {"provision_kind": "rule"}),
        (ChangeKind.REMOVED, {"provision_kind": "guidance"}),
        (ChangeKind.ADDED, {}),
    ):
        await seed.event(kind, "C", "C@1", **details, scope="provision", path="art9")
    await seed.mark("C@1", provisions={"art1": {"kind": "evidential_provision"}})
    _, *events = _events(client, headers)
    assert [event["provision"]["kind"] for event in events] == ["rule", "guidance", None]


async def test_a_withdrawn_version_names_no_page(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    """As it names no source and no licence: the text is no longer ours to point at."""
    await seed.toy({"native_id": "V", "type": "manual"})
    new_text = (("1", None, "Een andere tekst."),)
    await seed.toy(
        {
            "native_id": "V",
            "type": "manual",
            "version": "V@2",
            "valid_from": "2026-07-01",
            "articles": new_text,
        }
    )
    await seed.mark("V@2", page_url=PAGE)
    assert _events(client, headers)[-1]["version"]["page_url"] == PAGE
    await seed.toy(seed.withdrawal("V", expression_native_id="V@2"))
    withdrawn = _events(client, headers)[-1]
    assert (withdrawn["kind"], withdrawn["version"]["native_id"]) == ("withdrawn", "V@2")
    assert withdrawn["version"]["page_url"] is None and withdrawn["provenance"] is None


def test_the_reference_names_every_kind_and_that_new_ones_can_come() -> None:
    described = ChangeEvent.model_fields["kind"].description or ""
    assert [kind for kind in ChangeKind if f"`{kind}`" not in described] == []
    assert "New kinds can be added" in described

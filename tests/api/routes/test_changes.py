"""The change feed: order, the opaque cursor, filters, withdrawals, and concurrency (W14)."""

import asyncio
import base64
import random
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import insert, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from lawc.api.routes import changes as changes_route
from lawc.api.schemas import changes as schemas
from lawc.db.models import ChangeEvent, ChangeKind, Work
from lawc.pipeline.classify import ChangeClass

if TYPE_CHECKING:
    from tests.api.routes.conftest import ExpectProblem, Seeder

REGULATION = ("regulation_v0", "regulation_v1", "regulation_latest")
LATEST = "BWBR0039792_2026-12-05_0"


def _ids(page: dict[str, Any]) -> list[int]:
    return [event["id"] for event in page["data"]]


async def _raw_event(url: str, work_id: int, *, count: int = 1) -> list[int]:
    """Commit `count` events of `work_id` from another connection, as a takedown would
    (no run), and return their ids."""
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.begin() as conn:
            ids = []
            for _ in range(count):
                result = await conn.execute(
                    insert(ChangeEvent)
                    .values(kind=ChangeKind.ADDED, work_id=work_id, details={"scope": "work"})
                    .returning(ChangeEvent.id)
                )
                ids.append(int(result.scalar_one()))
            return ids
    finally:
        await engine.dispose()


# --- what the feed serves ------------------------------------------------------------- #


async def test_the_feed_lists_published_events_in_order_with_provenance(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    await seed.golden("nl_bwb", *REGULATION)
    work_id = await seed.work_id("BWBR0039792")
    v1_id = await seed.expression_id("BWBR0039792_2026-08-11_1")
    latest_id = await seed.expression_id(LATEST)
    response = client.get("/v1/changes", headers=headers)
    assert response.status_code == 200, response.text
    page = response.json()
    assert page["has_more"] is False
    added, modified = page["data"]
    assert added["kind"] == "added" and added["scope"] == "work"
    # _0 and _1 both start on 2026-08-11 and arrive in one run, so the pipeline keeps the
    # one retrieved later (_1) and stores _0 as history (docs/pipeline.md, history rule).
    assert added["version"]["native_id"] == "BWBR0039792_2026-08-11_1"
    assert added["provision"] is None and added["previous_version_id"] is None
    assert added["change_class"] is None
    assert modified == {
        "id": modified["id"],
        "cursor": modified["cursor"],
        "kind": "modified",
        "scope": "provision",
        "recorded_at": modified["recorded_at"],
        "work": {
            "id": work_id,
            "source": "nl_bwb",
            "jurisdiction": "NL",
            "class": "legislation",
            "type": "ministeriele-regeling",
            "native_id": "BWBR0039792",
            "url": f"/v1/works/{work_id}",
        },
        "version": {
            "id": latest_id,
            "native_id": LATEST,
            "language": "nl",
            "valid_from": "2026-12-05",
            "state": None,
            "state_since": None,
            "page_url": None,
        },
        "previous_version_id": v1_id,
        "provision": {
            "path": "/Artikel1",
            "number": "1",
            "previous_path": "/Artikel1",
            "previous_number": "1",
            "kind": None,
            "text_changed": None,
            "similarity": None,
            "deleted_by": None,
            "deleted_since": None,
        },
        "change_class": "text",  # "operaties 2" became "opsporing"
        "correction": False,
        "state_change": None,
        "withdrawal": None,
        "provenance": modified["provenance"],
    }
    assert modified["provenance"]["source"] == "nl_bwb"
    assert modified["provenance"]["sha256"] == (
        "490e35a1d39388307bf7cd62488feb76a32e6dddc69a15c84546a288817f8523"
    )
    assert added["id"] < modified["id"]
    assert modified["recorded_at"].endswith("Z")
    # The page's cursor continues after its last event; nothing comes after it yet.
    after = client.get("/v1/changes", params={"cursor": page["next_cursor"]}, headers=headers)
    assert after.json() == {"data": [], "has_more": False, "next_cursor": page["next_cursor"]}


async def test_a_removed_provision_has_only_its_previous_path(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    two = (("1", None, "Eerste."), ("2", None, "Tweede."))
    await seed.toy({"native_id": "R", "version": "R@1", "articles": two})
    await seed.toy(
        {"native_id": "R", "version": "R@2", "valid_from": "2026-07-01", "articles": two[:1]}
    )
    [removed] = [e for e in client.get("/v1/changes", headers=headers).json()["data"][1:]]
    assert removed["kind"] == "removed"
    assert removed["provision"] == {
        "path": None,
        "number": None,
        "previous_path": "art2",
        "previous_number": "2",
        "kind": None,
        "text_changed": None,
        "similarity": None,
        "deleted_by": None,
        "deleted_since": None,
    }


@pytest.mark.parametrize(
    ("stored", "served"),
    [
        ("{}", None),  # published before there were classes
        # Written by a later release that was rolled back: an unknown word, never an error.
        ('{"change_class": "translation"}', "translation"),
    ],
)
async def test_an_event_is_served_with_the_class_it_was_stored_with(
    client: TestClient,
    headers: dict[str, str],
    seed: "Seeder",
    sessions: async_sessionmaker[AsyncSession],
    stored: str,
    served: str | None,
) -> None:
    articles = (("1", None, "De boete is € 100."),), (("1", None, "De boete is € 200."),)
    await seed.toy({"native_id": "O", "version": "O@1", "articles": articles[0]})
    await seed.toy(
        {"native_id": "O", "version": "O@2", "valid_from": "2026-07-01", "articles": articles[1]}
    )
    [_, event] = client.get("/v1/changes", headers=headers).json()["data"]
    assert event["change_class"] == "figures"
    async with sessions.begin() as session:
        await session.execute(text("ALTER TABLE change_event DISABLE TRIGGER USER"))
        await session.execute(
            text(
                "UPDATE change_event SET details = details - 'change_class' "
                "|| CAST(:stored AS jsonb) WHERE id = :id"
            ),
            {"id": event["id"], "stored": stored},
        )
        await session.execute(text("ALTER TABLE change_event ENABLE TRIGGER USER"))
    [_, old] = client.get("/v1/changes", headers=headers).json()["data"]
    assert old == event | {"change_class": served}


def test_the_reference_names_every_class() -> None:
    described = schemas.ChangeEvent.model_fields["change_class"].description or ""
    assert [name for name in ChangeClass if f"`{name}`" not in described] == []


async def test_withdrawn_works_keep_only_their_withdrawn_event(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    """F6: clients get the `withdrawn` event to delete their copies, and the work's earlier
    events are no longer served."""
    await seed.toy({"native_id": "STAYS"}, {"native_id": "GOES"})
    stays, goes = await seed.work_id("STAYS"), await seed.work_id("GOES")
    await seed.toy(seed.withdrawal("GOES"))
    events = client.get("/v1/changes", headers=headers).json()["data"]
    assert [(e["kind"], e["work"]["id"]) for e in events] == [
        ("added", stays),
        ("withdrawn", goes),
    ]
    withdrawn = events[1]
    assert withdrawn["scope"] == "work"
    assert withdrawn["withdrawal"] == {"reason": "source_withdrawn"}
    assert withdrawn["provenance"] is None and withdrawn["version"] is None
    assert withdrawn["work"]["native_id"] == "GOES"


async def test_a_withdrawn_version_names_the_version_but_serves_no_text(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    await seed.toy({"native_id": "V", "version": "V@1"})
    await seed.toy({"native_id": "V", "version": "V@2", "valid_from": "2026-07-01"})
    await seed.toy(seed.withdrawal("V", expression_native_id="V@2"))
    withdrawn = client.get("/v1/changes", headers=headers).json()["data"][-1]
    assert withdrawn["kind"] == "withdrawn" and withdrawn["scope"] == "expression"
    assert withdrawn["version"] == {
        "id": await seed.expression_id("V@2"),
        "native_id": "V@2",
        "language": "nl",
        "valid_from": "2026-07-01",
        "state": None,
        "state_since": None,
        "page_url": None,
    }
    assert withdrawn["provenance"] is None


# --- filters -------------------------------------------------------------------------- #


async def test_filters_keep_the_events_of_matching_works(
    client: TestClient, headers: dict[str, str], seed: "Seeder", expect_problem: "ExpectProblem"
) -> None:
    await seed.golden("nl_bwb", *REGULATION)
    await seed.golden("nl_bwb", "grondwet")
    await seed.toy({"native_id": "T1", "type": "besluit"})
    regulation, grondwet = await seed.work_id("BWBR0039792"), await seed.work_id("BWBR0001840")

    def works(**params: Any) -> list[int]:
        response = client.get("/v1/changes", params=params, headers=headers)
        assert response.status_code == 200, response.text
        return [event["work"]["id"] for event in response.json()["data"]]

    toy = await seed.work_id("T1")
    assert works() == [regulation, regulation, grondwet, toy]
    assert works(jurisdiction="nl") == [regulation, regulation, grondwet]
    assert works(source="toy_source") == [toy]
    assert works(type="wet") == [grondwet]
    assert works(type="besluit", jurisdiction="XX") == [toy]
    assert works(work=regulation) == [regulation, regulation]
    assert works(work=10**9) == []
    body = expect_problem(
        client.get("/v1/changes", params={"jurisdiction": "FR"}, headers=headers),
        422,
        "invalid-request",
    )
    assert "NL" in body["detail"] and "XX" in body["detail"]


async def test_a_filtered_reader_moves_past_events_it_does_not_match(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    await seed.golden("nl_bwb", "grondwet")
    every = client.get("/v1/changes", headers=headers).json()
    toy_only = client.get("/v1/changes", params={"source": "toy_source"}, headers=headers).json()
    assert toy_only["data"] == []
    # The empty page's cursor is past the grondwet's event, not back at the start.
    assert toy_only["next_cursor"] == every["next_cursor"]
    await seed.toy({"native_id": "NEW"})
    following = client.get(
        "/v1/changes",
        params={"source": "toy_source", "cursor": toy_only["next_cursor"]},
        headers=headers,
    ).json()
    assert [e["work"]["native_id"] for e in following["data"]] == ["NEW"]


# --- paging and the cursor ------------------------------------------------------------ #


async def test_pages_follow_one_another_and_each_event_resumes_after_itself(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    await seed.toy(*({"native_id": f"P{n}"} for n in range(5)))
    every = _ids(client.get("/v1/changes", headers=headers).json())
    assert len(every) == 5
    first = client.get("/v1/changes", params={"limit": 2}, headers=headers).json()
    assert first["has_more"] is True and _ids(first) == every[:2]
    assert first["next_cursor"] == first["data"][-1]["cursor"]
    second = client.get(
        "/v1/changes", params={"limit": 2, "cursor": first["next_cursor"]}, headers=headers
    ).json()
    assert _ids(second) == every[2:4] and second["has_more"] is True
    third = client.get(
        "/v1/changes", params={"limit": 2, "cursor": second["next_cursor"]}, headers=headers
    ).json()
    assert _ids(third) == every[4:] and third["has_more"] is False
    middle = client.get("/v1/changes", headers=headers).json()["data"][2]
    resumed = client.get("/v1/changes", params={"cursor": middle["cursor"]}, headers=headers)
    assert _ids(resumed.json()) == every[3:]


async def test_start_latest_follows_only_new_events(
    client: TestClient, headers: dict[str, str], seed: "Seeder", expect_problem: "ExpectProblem"
) -> None:
    await seed.toy({"native_id": "OLD"})
    latest = client.get("/v1/changes", params={"start": "latest"}, headers=headers).json()
    assert latest["data"] == [] and latest["has_more"] is False
    await seed.toy({"native_id": "NEW"})
    new = client.get("/v1/changes", params={"cursor": latest["next_cursor"]}, headers=headers)
    assert [e["work"]["native_id"] for e in new.json()["data"]] == ["NEW"]
    earliest = client.get("/v1/changes", params={"start": "earliest"}, headers=headers).json()
    assert [e["work"]["native_id"] for e in earliest["data"]] == ["OLD", "NEW"]
    both = client.get(
        "/v1/changes", params={"start": "latest", "cursor": latest["next_cursor"]}, headers=headers
    )
    expect_problem(both, 422, "invalid-request")
    expect_problem(
        client.get("/v1/changes", params={"start": "now"}, headers=headers), 422, "invalid-request"
    )


async def test_an_empty_feed_still_gives_a_cursor(
    client: TestClient, headers: dict[str, str]
) -> None:
    page = client.get("/v1/changes", headers=headers).json()
    assert page["data"] == [] and page["has_more"] is False
    assert isinstance(page["next_cursor"], str)


@pytest.mark.parametrize(
    "cursor",
    [
        "x",
        "@@@@",
        base64.urlsafe_b64encode(b"c1:-1").decode().rstrip("="),
        base64.urlsafe_b64encode(b"c1:abc").decode().rstrip("="),
        base64.urlsafe_b64encode(b"zz:1").decode().rstrip("="),
        # Python's int() refuses more than 4,300 digits; it must still be a 422.
        base64.urlsafe_b64encode(b"c1:" + b"9" * 4400).decode().rstrip("="),
    ],
)
async def test_a_damaged_cursor_is_a_422_that_says_what_to_do(
    client: TestClient, headers: dict[str, str], expect_problem: "ExpectProblem", cursor: str
) -> None:
    body = expect_problem(
        client.get("/v1/changes", params={"cursor": cursor}, headers=headers),
        422,
        "invalid-request",
    )
    assert body["errors"][0]["location"] == "query.cursor"
    assert "next_cursor" in body["detail"]


async def test_a_cursor_from_another_endpoint_or_ahead_of_the_feed_is_refused(
    client: TestClient, headers: dict[str, str], seed: "Seeder", expect_problem: "ExpectProblem"
) -> None:
    await seed.toy({"native_id": "A"}, {"native_id": "B"})
    works_cursor = client.get("/v1/works", params={"limit": 1}, headers=headers).json()
    body = expect_problem(
        client.get("/v1/changes", params={"cursor": works_cursor["next_cursor"]}, headers=headers),
        422,
        "invalid-request",
    )
    assert "/v1/works" in body["detail"]
    ahead = base64.urlsafe_b64encode(b"c1:999999").decode().rstrip("=")
    body = expect_problem(
        client.get("/v1/changes", params={"cursor": ahead}, headers=headers),
        422,
        "invalid-request",
    )
    assert "ahead" in body["detail"]


# --- acceptance: the cursor under concurrent inserts ---------------------------------- #


async def test_a_page_and_its_next_cursor_come_from_one_snapshot(
    client: TestClient,
    headers: dict[str, str],
    seed: "Seeder",
    fresh_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An event that commits while a page is being read is not stepped over: it is on the
    next page. (If the feed's end were read after the page, in a later snapshot, the
    page's cursor would jump past the new event and the client would never see it.)"""
    await seed.toy({"native_id": "A"})
    work_id = await seed.work_id("A")
    original = changes_route.events_after
    committed: list[int] = []

    async def events_then_a_commit(*args: Any, **kwargs: Any) -> list[ChangeEvent]:
        rows = await original(*args, **kwargs)
        if not committed:
            committed.extend(await _raw_event(fresh_database_url, work_id))
        return rows

    monkeypatch.setattr(changes_route, "events_after", events_then_a_commit)
    first = client.get("/v1/changes", headers=headers).json()
    assert committed and committed[0] not in _ids(first)
    second = client.get("/v1/changes", params={"cursor": first["next_cursor"]}, headers=headers)
    assert _ids(second.json()) == committed


async def test_the_cursor_never_repeats_or_skips_an_event_under_concurrent_publishes(
    make_app: Callable[..., FastAPI],
    headers: dict[str, str],
    seed: "Seeder",
    sessions: async_sessionmaker[AsyncSession],
    fresh_database_url: str,
) -> None:
    """W14 criterion 3. Three readers page through the feed (two of them filtered) while
    pipeline runs publish and other writers commit events slowly, holding their ids
    open. Every reader sees each matching event exactly once, in id order.

    Seen red with the feed's serialising trigger dropped from the test database: the
    readers at the end of the feed then step over ids that commit late."""
    await seed.golden("nl_bwb", "grondwet", "treaty")
    nl_works = [await seed.work_id("BWBR0001840"), await seed.work_id("BWBV0001716")]
    harness = seed.harness("toy_source")
    runs = [
        await harness.run(*(harness.document(f"R{run}-{n}") for n in range(3))) for run in range(4)
    ]
    rng = random.Random(14)  # noqa: S311 - jitter for a test, not security
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    writers_done = asyncio.Event()

    async def slow_writer(work_id: int) -> None:
        for _ in range(10):
            async with engine.begin() as conn:
                for _ in range(rng.randint(1, 3)):
                    await conn.execute(
                        insert(ChangeEvent).values(
                            kind=ChangeKind.ADDED, work_id=work_id, details={"scope": "work"}
                        )
                    )
                    await asyncio.sleep(rng.uniform(0, 0.03))  # ids drawn, not yet committed

    async def publisher(run_id: int) -> None:
        await asyncio.sleep(rng.uniform(0, 0.05))
        outcome = await harness.publish(run_id)
        assert outcome.published

    async def writers() -> None:
        try:
            await asyncio.gather(
                *(slow_writer(work_id) for work_id in nl_works),
                *(publisher(run_id) for run_id in runs),
            )
        finally:
            writers_done.set()

    async def reader(http: httpx2.AsyncClient, limit: int, **filters: str) -> list[int]:
        seen: list[int] = []
        cursor: str | None = None
        while True:
            finished = writers_done.is_set()  # read before the request starts
            params: dict[str, Any] = {**filters, "limit": limit}
            if cursor is not None:
                params["cursor"] = cursor
            response = await http.get("/v1/changes", params=params, headers=headers)
            assert response.status_code == 200, response.text
            page = response.json()
            seen.extend(_ids(page))
            cursor = page["next_cursor"]
            if not page["has_more"]:
                if finished:
                    return seen
                await asyncio.sleep(0.005)

    transport = httpx2.ASGITransport(app=make_app())
    try:
        async with httpx2.AsyncClient(transport=transport, base_url="http://api.test") as http:
            # Large pages keep a reader at the end of the feed while writers are open,
            # where a skip would happen; small pages exercise `has_more`.
            _, every, nl, toy = await asyncio.gather(
                writers(),
                reader(http, 1000),
                reader(http, 2, jurisdiction="NL"),
                reader(http, 1000, source="toy_source"),
            )
    finally:
        await engine.dispose()

    async with sessions() as session:
        rows = (
            await session.execute(
                select(ChangeEvent.id, Work.jurisdiction)
                .join(Work, Work.id == ChangeEvent.work_id)
                .order_by(ChangeEvent.id)
            )
        ).all()
    assert len(rows) > 20
    assert every == [event_id for event_id, _ in rows]
    assert nl == [event_id for event_id, jurisdiction in rows if jurisdiction == "NL"]
    assert toy == [event_id for event_id, jurisdiction in rows if jurisdiction == "XX"]


@pytest.mark.parametrize(
    ("path", "params"),
    [
        ("/v1/resolve", {"id": "a\x00b"}),
        ("/v1/resolve", {"id": "a", "scheme": "\x00"}),
        ("/v1/works", {"q": "a\x00b"}),
        ("/v1/works", {"type": "\x00"}),
        ("/v1/works/1/provisions/a%00b", {}),
        ("/v1/search", {"q": "\x00"}),
        ("/v1/search", {"q": "huur", "type": "\x00"}),
        ("/v1/changes", {"type": "\x00"}),
        ("/v1/publications", {"type": "\x00"}),
    ],
)
async def test_a_nul_byte_in_a_parameter_is_a_422_not_a_500(
    client: TestClient,
    headers: dict[str, str],
    expect_problem: "ExpectProblem",
    path: str,
    params: dict[str, str],
) -> None:
    """Postgres text can't hold NUL, so the API refuses it before any query runs."""
    body = expect_problem(client.get(path, params=params, headers=headers), 422, "invalid-request")
    assert "NUL" in body["detail"]

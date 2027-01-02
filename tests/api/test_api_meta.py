"""The coverage endpoints: jurisdictions, sources and a source's status from its runs."""

from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Run, RunKind, RunStatus, RunVerdict, Source
from lawc.health import last_good_runs

if TYPE_CHECKING:
    from tests.api.conftest import IssueKey

T0 = datetime(2026, 12, 10, 4, 30, tzinfo=UTC)


@pytest.fixture
async def headers(issue_key: "IssueKey") -> dict[str, str]:
    issued = await issue_key()
    return {"Authorization": f"Bearer {issued.key}"}


def test_jurisdictions_list_each_code_with_its_sources(
    client: TestClient, headers: dict[str, str]
) -> None:
    response = client.get("/v1/jurisdictions", headers=headers)
    assert response.status_code == 200
    assert response.json() == {"data": [{"code": "XX", "name": None, "sources": ["toy_source"]}]}


def test_sources_carry_their_licence_and_attribution(
    client: TestClient, headers: dict[str, str], toy: RegisteredSource
) -> None:
    response = client.get("/v1/sources", headers=headers)
    assert response.status_code == 200
    assert response.json() == {
        "data": [
            {
                "key": "toy_source",
                "name": "Toy source",
                "jurisdiction": "XX",
                "description": "A tiny JSON API used by the framework's own tests.",
                "enabled": False,
                "extents": [
                    {"code": code, "name": name} for code, name in toy.config.extents.items()
                ],
                "licence": {
                    "name": "CC0 1.0",
                    "url": "https://creativecommons.org/publicdomain/zero/1.0/",
                },
                "attribution": "Toy data, no attribution needed.",
                "status_url": "/v1/sources/toy_source/status",
            }
        ]
    }


def test_a_source_that_never_ran_has_no_runs(client: TestClient, headers: dict[str, str]) -> None:
    response = client.get("/v1/sources/toy_source/status", headers=headers)
    assert response.status_code == 200
    body = response.json()
    assert body == {
        "source": "toy_source",
        "enabled": False,
        "checked_at": "2026-12-14T17:00:00Z",
        "last_run": None,
        "last_judged_run": None,
        "last_published_run": None,
    }


def test_an_unknown_source_is_a_404_that_names_the_known_ones(
    client: TestClient, headers: dict[str, str]
) -> None:
    response = client.get("/v1/sources/nl_nope/status", headers=headers)
    assert response.status_code == 404
    body = response.json()
    assert body["type"] == "/problems/unknown-source"
    assert "nl_nope" in body["detail"]
    assert "toy_source" in body["detail"]
    assert "/v1/sources" in body["detail"]


async def _seed_runs(sessions: async_sessionmaker[AsyncSession]) -> int:
    """Four runs of the toy source: published, quarantined, released (held, then
    published), and one still running. Returns the source id."""
    async with sessions.begin() as session:
        source = Source(key="toy_source", name="Toy source", jurisdiction="XX")
        session.add(source)
        await session.flush()

        def run(day: int, **fields: Any) -> Run:
            started = T0 + timedelta(days=day)
            values: dict[str, Any] = {
                "source_id": source.id,
                "kind": RunKind.SCHEDULED,
                "status": RunStatus.SUCCEEDED,
                "started_at": started,
                "finished_at": started + timedelta(minutes=5),
                "verdict_reason": "an internal reason: OperationalError at db.internal:5432",
            }
            return Run(**(values | fields))

        session.add_all(
            [
                run(0, verdict=RunVerdict.PUBLISHABLE),
                # Held on day 1 and released by hand on day 3: published, finished on day 1.
                run(1, verdict=RunVerdict.PUBLISHABLE, kind=RunKind.MANUAL),
                run(2, verdict=RunVerdict.QUARANTINED),
                run(
                    3, status=RunStatus.RUNNING, finished_at=None, verdict=None, verdict_reason=None
                ),
            ]
        )
        return source.id


async def test_status_reports_the_latest_run_verdict_and_published_run(
    client: TestClient, headers: dict[str, str], sessions: async_sessionmaker[AsyncSession]
) -> None:
    await _seed_runs(sessions)
    response = client.get("/v1/sources/toy_source/status", headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["last_run"] == {
        "kind": "scheduled",
        "status": "running",
        "started_at": "2026-12-13T04:30:00Z",
        "finished_at": None,
        "verdict": None,
        "reason": "The run is in progress.",
    }
    judged = body["last_judged_run"]
    assert (judged["started_at"], judged["verdict"]) == ("2026-12-12T04:30:00Z", "quarantined")
    assert "nothing from it was published" in judged["reason"]
    published = body["last_published_run"]
    assert published["finished_at"] == "2026-12-11T04:35:00Z"
    assert published["kind"] == "manual"
    assert published["verdict"] == "publishable"
    assert "internal" not in response.text
    assert "5432" not in response.text


async def test_a_run_that_only_kept_copies_is_no_run_of_the_source_for_a_client(
    client: TestClient, headers: dict[str, str], sessions: async_sessionmaker[AsyncSession]
) -> None:
    """After the switch to publishing: such a run never gets a verdict, so none is awaited."""
    source_id = await _seed_runs(sessions)
    ask = "/v1/sources/toy_source/status"
    before = client.get(ask, headers=headers).json()
    async with sessions.begin() as session:
        started = T0 + timedelta(days=9)
        for status, ended in ((RunStatus.SUCCEEDED, started), (RunStatus.RUNNING, None)):
            session.add(
                Run(
                    source_id=source_id,
                    status=status,
                    started_at=started,
                    finished_at=ended,
                    stats={"copies": {"complete": True}},
                )
            )
    after = client.get(ask, headers=headers).json()
    assert after | {"checked_at": None} == before | {"checked_at": None}


async def test_the_published_run_agrees_with_the_health_gauge(
    client: TestClient, headers: dict[str, str], sessions: async_sessionmaker[AsyncSession]
) -> None:
    await _seed_runs(sessions)
    published = client.get("/v1/sources/toy_source/status", headers=headers).json()[
        "last_published_run"
    ]
    async with sessions() as session:
        gauge = await last_good_runs(session, ["toy_source"])
    finished = datetime.fromisoformat(published["finished_at"].replace("Z", "+00:00"))
    assert gauge == {"toy_source": finished}


@pytest.mark.parametrize(
    ("verdict", "status", "phrase"),
    [
        (RunVerdict.PUBLISHABLE, RunStatus.SUCCEEDED, "were published"),
        (RunVerdict.QUARANTINED, RunStatus.FAILED, "last published data"),
        (RunVerdict.HELD, RunStatus.SUCCEEDED, "The run's changes are held for review before they"),
        (RunVerdict.BLOCKED, RunStatus.FAILED, "refused"),
        (None, RunStatus.SUCCEEDED, "waiting for its verdict"),
        (None, RunStatus.FAILED, "failed before its health checks"),
        (None, RunStatus.CANCELLED, "was cancelled"),
    ],
)
async def test_each_verdict_has_a_client_facing_reason(
    client: TestClient,
    headers: dict[str, str],
    sessions: async_sessionmaker[AsyncSession],
    verdict: RunVerdict | None,
    status: RunStatus,
    phrase: str,
) -> None:
    async with sessions.begin() as session:
        source = Source(key="toy_source", name="Toy source", jurisdiction="XX")
        session.add(source)
        await session.flush()
        session.add(
            Run(
                source_id=source.id,
                status=status,
                started_at=T0,
                finished_at=T0 + timedelta(minutes=1),
                verdict=verdict,
                verdict_reason="x",
            )
        )
    body = client.get("/v1/sources/toy_source/status", headers=headers).json()
    assert phrase in body["last_run"]["reason"]

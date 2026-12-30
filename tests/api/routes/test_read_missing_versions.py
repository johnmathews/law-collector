"""`missing_versions`: the API says when it knows of a newer version than the one it shows
(W75, docs/api.md §7.2). Rows of `missing_version` against real published documents."""

from collections.abc import Awaitable, Callable
from datetime import date
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from lawc.db.models import Source
from lawc.db.models.missing import MissingReason, MissingVersion

if TYPE_CHECKING:
    from tests.api.routes.conftest import Seeder

Miss = Callable[..., Awaitable[None]]


@pytest.fixture
def miss(sessions: async_sessionmaker[AsyncSession]) -> Miss:
    """`miss(work, "2026-03-01", ...)`: versions of a law that we know of and do not have."""

    async def add(work: str, *starts: str, language: str = "nl") -> None:
        async with sessions.begin() as session:
            source_id = await session.scalar(select(Source.id).where(Source.key == "toy_source"))
            assert source_id is not None
            for start in starts:
                session.add(
                    MissingVersion(
                        source_id=source_id,
                        native_id=f"{work}@{start}.{language}",
                        work_native_id=work,
                        language=language,
                        valid_from=date.fromisoformat(start),
                        name=f"{work}-{start}",
                        reason=MissingReason.NOT_READABLE,
                    )
                )

    return add


def _starts(answer: dict[str, Any]) -> list[str]:
    return [missing["valid_from"] for missing in answer["missing_versions"]]


@pytest.fixture
async def law(seed: "Seeder", miss: Miss) -> int:
    """WET: held from 2020 and from 2024; missing from 2018, 2022, 2025, 2026 and 2099."""
    await seed.toy(
        {"native_id": "WET", "version": "WET@1", "valid_from": "2020-01-01"},
        {"native_id": "WET", "version": "WET@2", "valid_from": "2024-01-01"},
        {"native_id": "PLAIN"},
    )
    await miss("WET", "2018-01-01", "2022-01-01", "2025-01-01", "2026-01-01", "2099-01-01")
    await miss("WET", "2026-02-01", language="en")
    return await seed.work_id("WET")


async def test_a_law_names_the_newer_versions_we_do_not_have(
    client: TestClient, headers: dict[str, str], law: int
) -> None:
    """Newer than the version shown, in its language, started by the date asked for."""
    now = client.get(f"/v1/works/{law}", headers=headers).json()
    assert now["version"]["valid_from"] == "2024-01-01"
    assert now["missing_versions"] == [
        {
            "language": "nl",
            "valid_from": "2025-01-01",
            "name": "WET-2025-01-01",
            "reason": "not_readable",
        },
        {
            "language": "nl",
            "valid_from": "2026-01-01",
            "name": "WET-2026-01-01",
            "reason": "not_readable",
        },
    ]


async def test_a_version_we_have_under_another_id_is_not_missing(
    client: TestClient, headers: dict[str, str], law: int, miss: Miss
) -> None:
    """The source may list one version under two ids. It starts on the same day, so no answer
    names it: not as newer than the version shown, and not among the versions."""
    await miss("WET", "2024-01-01")
    for path in (f"/v1/works/{law}", f"/v1/works/{law}/versions"):
        answer = client.get(path, headers=headers).json()
        assert answer["missing_versions"] and "2024-01-01" not in _starts(answer), path


@pytest.mark.parametrize(
    ("as_of", "missing"),
    [
        ("2021-01-01", []),
        ("2022-01-01", ["2022-01-01"]),
        ("2024-01-01", []),
        ("2025-06-01", ["2025-01-01"]),
    ],
)
async def test_as_of_a_date_only_what_had_started_by_then(
    client: TestClient, headers: dict[str, str], law: int, as_of: str, missing: list[str]
) -> None:
    for path in (f"/v1/works/{law}", f"/v1/works/{law}/provisions/art1"):
        answer = client.get(path, params={"as_of": as_of}, headers=headers).json()
        assert _starts(answer) == missing, path


async def test_the_list_of_versions_names_every_missing_one(
    client: TestClient, headers: dict[str, str], law: int
) -> None:
    answer = client.get(f"/v1/works/{law}/versions", headers=headers).json()
    found = [(row["language"], row["valid_from"]) for row in answer["missing_versions"]]
    assert found == [
        ("en", "2026-02-01"),
        ("nl", "2018-01-01"),
        ("nl", "2022-01-01"),
        ("nl", "2025-01-01"),
        ("nl", "2026-01-01"),
        ("nl", "2099-01-01"),
    ]
    english = client.get(f"/v1/works/{law}/versions?lang=EN", headers=headers).json()
    assert [row["language"] for row in english["missing_versions"]] == ["en"]


async def test_a_diff_names_what_either_side_misses(
    client: TestClient, headers: dict[str, str], law: int
) -> None:
    def missing(start: str, end: str) -> list[str]:
        query = {"from": start, "to": end}
        return _starts(client.get(f"/v1/works/{law}/diff", params=query, headers=headers).json())

    assert missing("2021-01-01", "2024-06-01") == []
    assert missing("2023-01-01", "2024-06-01") == ["2022-01-01"]
    assert missing("2023-01-01", "2025-06-01") == ["2022-01-01", "2025-01-01"]
    assert missing("2025-02-01", "2025-06-01") == ["2025-01-01"]


async def test_lists_and_hits_name_the_newest_missing_one(
    client: TestClient, headers: dict[str, str], law: int
) -> None:
    def by_work(path: str, **query: str) -> dict[str, list[str]]:
        response = client.get(path, params=query, headers=headers)
        assert response.status_code == 200, response.text
        return {row["work"]["native_id"]: _starts(row) for row in response.json()["data"]}

    assert by_work("/v1/works") == {"WET": ["2026-01-01"], "PLAIN": []}
    assert by_work("/v1/works", in_force_on="2022-06-01") == {"WET": ["2022-01-01"]}
    assert by_work("/v1/search", q="wet") == {"WET": ["2026-01-01"], "PLAIN": []}
    assert by_work("/v1/search", q="wet", as_of="2025-06-01")["WET"] == ["2025-01-01"]


async def test_a_page_reads_them_in_one_query(
    client: TestClient,
    headers: dict[str, str],
    seed: "Seeder",
    miss: Miss,
    api_engine: AsyncEngine,
) -> None:
    await seed.toy(*({"native_id": f"E{n:02}"} for n in range(12)))
    for number in range(12):
        await miss(f"E{number:02}", "2026-02-01", "2026-03-01")
    statements: list[str] = []

    def record(*args: Any) -> None:
        statements.append(args[2])

    event.listen(api_engine.sync_engine, "before_cursor_execute", record)
    try:
        for path in ("/v1/works?limit=1000", "/v1/search?q=wet&limit=50"):
            statements.clear()
            data = client.get(path, headers=headers).json()["data"]
            assert [_starts(row) for row in data] == [["2026-03-01"]] * 12, path
            assert sum("missing_version" in statement for statement in statements) == 1, path
    finally:
        event.remove(api_engine.sync_engine, "before_cursor_execute", record)

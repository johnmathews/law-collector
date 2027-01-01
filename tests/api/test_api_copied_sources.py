"""Clients do not see a source that only keeps daily copies (docs/collectors.md §6.6).

It publishes nothing yet, so it is the owner's matter: not in a list, a filter, a hint or a page.
"""

import re
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncEngine

import lawc.api
from lawc.api.app import create_app
from lawc.collectors.registry import RegisteredSource, Registry
from lawc.config import Settings
from lawc.webhooks.schemas import WatchCreate
from lawc.webhooks.watches import WatchRequestError, checked_spec

if TYPE_CHECKING:
    from tests.api.conftest import IssueKey

HIDDEN, LAND = "hidden_source", "YY"


@pytest.fixture
def registry(toy: RegisteredSource) -> Registry:
    changes = {"key": HIDDEN, "jurisdiction": LAND, "collect_only": True}
    hidden = replace(toy, key=HIDDEN, config=toy.config.model_copy(update=changes))
    return Registry([toy, hidden])


@pytest.fixture
async def get(
    fresh_database_url: str, api_engine: AsyncEngine, registry: Registry, issue_key: "IssueKey"
) -> Callable[[str], tuple[int, str]]:
    settings = Settings(_env_file=None, database_url=fresh_database_url)
    client = TestClient(create_app(settings, engine=api_engine, registry=registry))
    headers = {"Authorization": f"Bearer {(await issue_key()).key}"}

    def ask(path: str) -> tuple[int, str]:
        response = client.get(path, headers=headers)
        return response.status_code, response.text

    return ask


@pytest.mark.parametrize(
    ("path", "status"),
    [
        ("/v1/sources", 200),
        ("/v1/jurisdictions", 200),
        (f"/v1/sources/{HIDDEN}/status", 404),
        (f"/v1/works?source={HIDDEN}", 422),
        (f"/v1/works?jurisdiction={LAND}", 422),
        ("/v1/works?source=nope", 422),
        ("/v1/works?jurisdiction=ZZ", 422),
    ],
)
def test_no_answer_shows_the_source(
    get: Callable[[str], tuple[int, str]], path: str, status: int
) -> None:
    code, body = get(path)
    assert code == status
    # An error repeats what was asked, and then lists what there is.
    hint = re.search(r"(?:sources|covers) are: ([^.(]*)", body)
    assert (hint is None) is (status == 200)
    listed = hint[1] if hint is not None else body
    assert HIDDEN not in listed
    assert f'"{LAND}"' not in listed
    assert "toy_source" in body or "XX" in body


@pytest.mark.parametrize("field", ["source", "jurisdiction"])
def test_a_watch_cannot_name_it(registry: Registry, field: str) -> None:
    value = {"source": HIDDEN, "jurisdiction": LAND}[field]
    body = WatchCreate.model_validate({"url": "https://example.com/hook", field: value})
    settings = Settings(_env_file=None)
    with pytest.raises(WatchRequestError) as refused:
        checked_spec(body, settings=settings, registry=registry)
    named = str(refused.value.detail).partition("Send one of")[2]
    assert named.strip()
    assert value not in named
    shown = {"source": "toy_source", "jurisdiction": "XX"}[field]
    body = WatchCreate.model_validate({"url": "https://example.com/hook", field: shown})
    assert checked_spec(body, settings=settings, registry=registry)


async def test_a_source_whose_copies_are_read_is_as_any_other(
    fresh_database_url: str, api_engine: AsyncEngine, registry: Registry, issue_key: "IssueKey"
) -> None:
    """Its documents and events are published, so a client has to find them."""
    hidden = registry.get(HIDDEN)
    read = replace(hidden, config=hidden.config.model_copy(update={"read_copies": True}))
    both = Registry([registry.get("toy_source"), read])
    settings = Settings(_env_file=None, database_url=fresh_database_url)
    client = TestClient(create_app(settings, engine=api_engine, registry=both))
    headers = {"Authorization": f"Bearer {(await issue_key()).key}"}
    listed = client.get("/v1/sources", headers=headers).json()["data"]
    assert [source["key"] for source in listed] == [HIDDEN, "toy_source"]
    assert LAND in client.get("/v1/jurisdictions", headers=headers).text
    for path in (
        f"/v1/sources/{HIDDEN}/status",
        f"/v1/works?source={HIDDEN}",
        f"/v1/works?jurisdiction={LAND}",
    ):
        assert client.get(path, headers=headers).status_code == 200, path
    for field, value in (("source", HIDDEN), ("jurisdiction", LAND)):
        body = WatchCreate.model_validate({"url": "https://example.com/hook", field: value})
        assert checked_spec(body, settings=Settings(_env_file=None), registry=both)


def test_every_list_of_the_api_takes_the_public_sources() -> None:
    """A list that is added later has to say `registry.public()` too. Only `registry.get`, for the
    licence of a text that is published already, reads all of them."""
    api = Path(lawc.api.__file__).parent
    listing = re.compile(
        r"(\bin|sorted\()\s*(context\.)?registry\b(?!\.public\(\))|registry\.keys\("
    )
    found = [
        f"{path.name}: {line.strip()}"
        for path in [*api.rglob("*.py"), api.parent / "webhooks" / "watches.py"]
        for line in path.read_text(encoding="utf-8").splitlines()
        if listing.search(line)
    ]
    assert found == []

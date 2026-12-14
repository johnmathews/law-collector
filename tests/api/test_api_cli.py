"""`lawc keys create|list|revoke` and `lawc openapi`, the command lines of the API."""

import json
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc import cli
from lawc.api.auth import hash_key
from lawc.config import get_settings
from lawc.db.models.api import ApiKey

KEY_LINE = re.compile(r"^lawc_[a-z0-9]{12}_[A-Za-z0-9]{43}$")


@pytest.fixture
def cli_database(fresh_database_url: str) -> Iterator[str]:
    """Point the CLI's settings at this test's database, undone before it is dropped."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("LAWC_DATABASE_URL", fresh_database_url)
        get_settings.cache_clear()
        yield fresh_database_url
    get_settings.cache_clear()


async def _keys(sessions: async_sessionmaker[AsyncSession]) -> list[ApiKey]:
    async with sessions() as session:
        return list((await session.scalars(select(ApiKey).order_by(ApiKey.id))).all())


async def test_create_prints_the_key_once_on_stdout_and_stores_its_hash(
    cli_database: str,
    sessions: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = await cli.main_async(
        ["keys", "create", "--owner", "ana@example.com", "--label", "ci", "--quota", "250"]
    )
    out, err = capsys.readouterr()
    assert code == 0
    lines = out.splitlines()
    assert len(lines) == 1 and KEY_LINE.match(lines[0]), out
    key = lines[0]
    assert "only time" in err
    assert key not in err
    [row] = await _keys(sessions)
    assert (row.prefix, row.owner, row.label, row.daily_quota) == (
        key[5:17],
        "ana@example.com",
        "ci",
        250,
    )
    assert row.key_sha256 == hash_key(key)


async def test_create_refuses_a_blank_owner_and_a_bad_quota(
    cli_database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await cli.main_async(["keys", "create", "--owner", "  "]) == 2
    assert "owner" in capsys.readouterr().err
    with pytest.raises(SystemExit) as excinfo:
        await cli.main_async(["keys", "create", "--owner", "a@b.c", "--quota", "0"])
    assert excinfo.value.code == 2


async def test_list_shows_each_key_without_its_secret(
    cli_database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    await cli.main_async(["keys", "create", "--owner", "ana@example.com"])
    first = capsys.readouterr().out.strip()
    await cli.main_async(["keys", "create", "--owner", "bo@example.com", "--quota", "5"])
    capsys.readouterr()
    await cli.main_async(["keys", "revoke", first[5:17]])
    capsys.readouterr()

    assert await cli.main_async(["keys", "list"]) == 0
    out = capsys.readouterr().out
    assert first[18:] not in out
    header, ana, bo = (re.split(r"\s{2,}", line.strip()) for line in out.splitlines())
    assert header == ["prefix", "owner", "label", "quota", "created", "revoked", "last used"]
    assert ana[:4] == [first[5:17], "ana@example.com", "-", "1000 (default)"]
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", ana[5]), ana  # revoked: a date
    assert ana[6] == "-"  # never used
    assert bo[1:4] == ["bo@example.com", "-", "5"]
    assert bo[5] == "-"  # not revoked


async def test_list_says_when_there_are_none(
    cli_database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await cli.main_async(["keys", "list"]) == 0
    assert "no API keys yet" in capsys.readouterr().out


async def test_revoke_revokes_and_explains_unknown_and_repeated_prefixes(
    cli_database: str,
    sessions: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
) -> None:
    await cli.main_async(["keys", "create", "--owner", "ana@example.com"])
    prefix = capsys.readouterr().out.strip()[5:17]

    assert await cli.main_async(["keys", "revoke", prefix]) == 0
    assert f"revoked {prefix}" in capsys.readouterr().out
    [row] = await _keys(sessions)
    assert row.revoked_at is not None

    assert await cli.main_async(["keys", "revoke", prefix]) == 0
    assert "already revoked" in capsys.readouterr().out

    assert await cli.main_async(["keys", "revoke", "nosuchprefix"]) == 2
    err = capsys.readouterr().err
    assert "no API key has the prefix nosuchprefix" in err
    assert "lawc keys list" in err


# --- lawc openapi -------------------------------------------------------------------- #


def test_openapi_writes_the_description(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    target = tmp_path / "openapi.json"
    assert cli.main(["openapi", "--output", str(target)]) == 0
    spec = json.loads(target.read_text(encoding="utf-8"))
    assert "/v1/sources" in spec["paths"]
    assert f"wrote {target}" in capsys.readouterr().err


def test_openapi_prints_to_stdout_by_default(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["openapi"]) == 0
    assert json.loads(capsys.readouterr().out)["info"]["title"] == "law-collector API"


def test_openapi_fails_when_the_description_cannot_be_built(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The CI step's gate: a description that cannot be generated must turn the step red.
    import lawc.api.app

    def broken(**kwargs: object) -> dict[str, object]:
        msg = "a response model cannot be described"
        raise TypeError(msg)

    monkeypatch.setattr(lawc.api.app, "get_openapi", broken)
    target = tmp_path / "openapi.json"
    assert cli.main(["openapi", "--output", str(target)]) == 1
    assert "could not build the OpenAPI description" in capsys.readouterr().err
    assert not target.exists()

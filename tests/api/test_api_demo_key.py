"""The local demo key (docs/api.md §9): public on purpose, so it must fail closed.

`lawc keys demo` seeds it, and only where `LAWC_ENV=local` was set explicitly. A request
never creates it. A deployment that forgets `LAWC_ENV` gets the default, `production`,
and must not open a key published in this repository. So each test says where
`LAWC_ENV` came from: nowhere (the default), an argument, the environment, or a `.env`
file. The test process runs with `LAWC_ENV=test` (tests/conftest.py); "nowhere" and
"a `.env` file" remove it first.
"""

import shutil
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from httpx2 import Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc import cli
from lawc.api.auth import DEMO_API_KEY, DEMO_PREFIX, ensure_demo_key, generate_key, hash_key
from lawc.config import Settings, get_settings
from lawc.db.models.api import ApiKey

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.api.conftest import MakeClient

REPO = Path(__file__).resolve().parents[2]
SOURCES = ["argument", "environment", "dotenv"]
# Settings a production process accepts, as environment variables (the database is the
# test's own, set separately).
REAL_S3 = {
    "LAWC_S3_ACCESS_KEY_ID": "GKaaaaaaaaaaaaaaaaaaaaaaaa",
    "LAWC_S3_SECRET_ACCESS_KEY": "a-real-secret",
    "LAWC_WEB_CLIENT_IP_HEADER": "CF-Connecting-IP",
}


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def explicit_local(
    source: str, patch: pytest.MonkeyPatch, tmp_path: Path, **values: Any
) -> Settings:
    """Settings with `LAWC_ENV=local` given by `source`, never by the default."""
    if source == "argument":
        return Settings(_env_file=None, env="local", **values)
    if source == "environment":
        patch.setenv("LAWC_ENV", "local")
        return Settings(_env_file=None, **values)
    patch.delenv("LAWC_ENV")  # an environment variable outranks `.env`
    env_file = tmp_path / ".env"
    env_file.write_text("LAWC_ENV=local\n", encoding="utf-8")
    return Settings(_env_file=env_file, **values)


async def _api_keys(sessions: async_sessionmaker[AsyncSession]) -> list[ApiKey]:
    async with sessions() as session:
        return list((await session.scalars(select(ApiKey).order_by(ApiKey.id))).all())


async def _seed(sessions: async_sessionmaker[AsyncSession], settings: Settings) -> Any:
    async with sessions.begin() as session:
        return await ensure_demo_key(session, settings)


def _refused_like_an_unknown_key(client: TestClient, response: Response) -> None:
    unknown = client.get("/v1/sources", headers=bearer(generate_key()))
    assert unknown.status_code == 401
    assert response.status_code == 401, response.text
    assert response.json() == unknown.json()
    assert response.headers["www-authenticate"] == unknown.headers["www-authenticate"]
    assert response.json()["type"] == "/problems/invalid-api-key"


# --- the settings ---------------------------------------------------------------------- #


def test_lawc_env_left_to_its_default_does_not_allow_demo_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("LAWC_ENV")
    monkeypatch.setenv("LAWC_DATABASE_URL", "postgresql+psycopg://lawc:real@db:5432/lawc")
    for name, value in REAL_S3.items():
        monkeypatch.setenv(name, value)
    settings = Settings(_env_file=None)
    assert settings.env == "production"  # the default (W18) ...
    assert settings.demo_credentials_allowed is False  # ... opens no demo credential


@pytest.mark.parametrize("source", SOURCES)
def test_lawc_env_local_set_explicitly_allows_demo_credentials(
    source: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # pydantic-settings marks a value from any source as set; only the default is not.
    settings = explicit_local(source, monkeypatch, tmp_path)
    assert "env" in settings.model_fields_set
    assert settings.demo_credentials_allowed is True


def test_a_dotenv_file_without_lawc_env_does_not_allow_demo_credentials(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("LAWC_LOG_LEVEL=DEBUG\n", encoding="utf-8")
    settings = Settings(_env_file=env_file)
    assert settings.log_level == "DEBUG"  # the file was read
    assert settings.demo_credentials_allowed is False


@pytest.mark.parametrize("env", ["test", "production"])
def test_any_other_lawc_env_does_not_allow_demo_credentials(
    env: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LAWC_ENV", env)
    monkeypatch.setenv("LAWC_DATABASE_URL", "postgresql+psycopg://lawc:real@db:5432/lawc")
    for name, value in REAL_S3.items():
        monkeypatch.setenv(name, value)
    assert Settings(_env_file=None).demo_credentials_allowed is False


# --- a request never seeds it ------------------------------------------------------------ #


async def test_outside_an_explicit_local_the_demo_key_is_refused_like_an_unknown_key(
    make_client: "MakeClient", sessions: async_sessionmaker[AsyncSession]
) -> None:
    client = make_client()  # the test process's LAWC_ENV=test (tests/conftest.py)
    _refused_like_an_unknown_key(client, client.get("/v1/sources", headers=bearer(DEMO_API_KEY)))
    assert await _api_keys(sessions) == []

    # Its row in the database (a local dump restored on a deployment that is not
    # LAWC_ENV=local) does not change that: the prefix is refused before the lookup.
    await _seed(sessions, Settings(_env_file=None, env="local"))
    _refused_like_an_unknown_key(client, client.get("/v1/sources", headers=bearer(DEMO_API_KEY)))


@pytest.mark.parametrize("source", SOURCES)
async def test_where_lawc_env_local_is_explicit_the_demo_key_works_once_seeded(
    source: str,
    make_client: "MakeClient",
    sessions: async_sessionmaker[AsyncSession],
    fresh_database_url: str,
    lawc_env: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    settings = explicit_local(source, lawc_env, tmp_path, database_url=fresh_database_url)
    client = make_client(settings)
    # Not seeded yet: the request creates nothing, so the key is just unknown.
    _refused_like_an_unknown_key(client, client.get("/v1/sources", headers=bearer(DEMO_API_KEY)))
    assert await _api_keys(sessions) == []

    await _seed(sessions, settings)
    response = client.get("/v1/sources", headers=bearer(DEMO_API_KEY))
    assert response.status_code == 200, response.text
    assert response.headers["ratelimit-limit"] == "1000"


@pytest.mark.parametrize("env", ["test", "production"])
async def test_other_environments_refuse_the_demo_key_even_with_its_row(
    env: str,
    make_client: "MakeClient",
    production_settings: "Callable[..., Settings]",
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    # A local process seeded the row; this process, on the same database (a copied local
    # database, say), must still refuse the key.
    await _seed(sessions, Settings(_env_file=None, env="local"))
    client = make_client(production_settings()) if env == "production" else make_client(env=env)
    _refused_like_an_unknown_key(client, client.get("/v1/sources", headers=bearer(DEMO_API_KEY)))


@pytest.mark.parametrize("env", [None, "local", "test", "production"])
async def test_a_demo_key_request_never_creates_a_row(
    env: str | None,
    make_client: "MakeClient",
    production_settings: "Callable[..., Settings]",
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    if env == "production":
        client = make_client(production_settings())
    elif env is None:
        client = make_client()
    else:
        client = make_client(env=env)
    for _ in range(3):
        client.get("/v1/sources", headers=bearer(DEMO_API_KEY))
    assert await _api_keys(sessions) == []


# --- seeding ------------------------------------------------------------------------------ #


async def test_seeding_the_demo_key_is_idempotent(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    settings = Settings(_env_file=None, env="local")
    first = await _seed(sessions, settings)
    second = await _seed(sessions, settings)
    assert (first.created, second.created) == (True, False)
    assert (first.revoked_at, second.revoked_at) == (None, None)
    rows = await _api_keys(sessions)
    assert [(row.prefix, row.owner, row.label, row.key_sha256) for row in rows] == [
        (DEMO_PREFIX, "demo@example.com", "demo", hash_key(DEMO_API_KEY))
    ]


@pytest.mark.parametrize(
    ("env", "reason"),
    [
        (None, "LAWC_ENV is not set"),
        ("test", "LAWC_ENV=test"),
        ("production", "LAWC_ENV=production"),
    ],
)
async def test_the_demo_key_cannot_be_seeded_unless_lawc_env_local_is_explicit(
    env: str | None,
    reason: str,
    production_settings: "Callable[..., Settings]",
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if env == "production":
        settings = production_settings()
    elif env is None:
        # The default, production, with real credentials. Only while the settings are
        # built: the database fixture's teardown reads the settings after the test.
        with monkeypatch.context() as patch:
            patch.delenv("LAWC_ENV")
            for name, value in REAL_S3.items():
                patch.setenv(name, value)
            settings = Settings(_env_file=None, database_url=production_settings().database_url)
    else:
        settings = Settings(_env_file=None, env=env)
    with pytest.raises(PermissionError, match=reason):
        await _seed(sessions, settings)
    assert await _api_keys(sessions) == []


# --- a stack configured from .env.example ------------------------------------------------- #


async def test_a_stack_configured_from_env_example_seeds_and_admits_the_demo_key(
    tmp_path: Path,
    fresh_database_url: str,
    lawc_env: pytest.MonkeyPatch,
    make_client: "MakeClient",
    sessions: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
) -> None:
    # `make up` copies .env.example to .env, and every process reads it. A verbatim copy
    # is this test's .env; only the database is the test's own (an environment variable
    # outranks .env), so the shared stack's database is never touched.
    env_file = tmp_path / ".env"
    shutil.copyfile(REPO / ".env.example", env_file)
    lawc_env.setitem(Settings.model_config, "env_file", env_file)
    lawc_env.delenv("LAWC_ENV")  # tests/conftest.py's LAWC_ENV=test would outrank .env
    lawc_env.setenv("LAWC_DATABASE_URL", fresh_database_url)
    get_settings.cache_clear()

    settings = get_settings()
    assert settings.env == "local"
    assert settings.demo_login_allowed is True

    assert await cli.main_async(["keys", "demo"]) == 0
    assert capsys.readouterr().out == f"{DEMO_API_KEY}\n"
    assert settings.demo_credentials_allowed is True
    [row] = await _api_keys(sessions)
    assert (row.prefix, row.owner) == (DEMO_PREFIX, "demo@example.com")

    response = make_client(settings).get("/v1/sources", headers=bearer(DEMO_API_KEY))
    assert response.status_code == 200, response.text

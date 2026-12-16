"""The local demo account: seeded only where `LAWC_ENV=local` was set explicitly."""

from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.accounts.demo import ensure_demo_account
from lawc.accounts.passwords import verify_password
from lawc.accounts.service import set_password
from lawc.api.auth import DEMO_PREFIX
from lawc.config import Settings
from lawc.db.models.accounts import Account
from lawc.db.models.api import ApiKey

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.accounts.conftest import Browser

PRODUCTION = {
    "s3_access_key_id": "GKaaaaaaaaaaaaaaaaaaaaaaaa",
    "s3_secret_access_key": "x",
    "web_client_ip_header": "CF-Connecting-IP",
}


async def _accounts(sessions: async_sessionmaker[AsyncSession]) -> list[Account]:
    async with sessions() as session:
        return list((await session.scalars(select(Account))).all())


async def test_the_demo_account_is_seeded_with_the_demo_login_and_owns_the_demo_key(
    sessions: async_sessionmaker[AsyncSession], make_settings: "Callable[..., Settings]"
) -> None:
    settings = make_settings(env="local")
    async with sessions.begin() as session:
        demo = await ensure_demo_account(session, settings)
    assert (demo.created, demo.email, demo.username) == (True, "demo@example.com", "demo")
    [account] = await _accounts(sessions)
    assert verify_password(account.password_hash, "demo-password")
    async with sessions() as session:
        key = await session.scalar(select(ApiKey).where(ApiKey.prefix == DEMO_PREFIX))
    assert key is not None and key.account_id == account.id


async def test_seeding_again_changes_nothing_but_a_changed_password(
    sessions: async_sessionmaker[AsyncSession], make_settings: "Callable[..., Settings]"
) -> None:
    from datetime import UTC, datetime

    settings = make_settings(env="local")
    async with sessions.begin() as session:
        await ensure_demo_account(session, settings)
    async with sessions.begin() as session:
        await set_password(
            session,
            email="demo@example.com",
            password="someone changed it",
            now=datetime.now(UTC),
        )
    async with sessions.begin() as session:
        again = await ensure_demo_account(session, settings)
    assert (again.created, again.password_reset) == (False, True)
    [account] = await _accounts(sessions)
    assert verify_password(account.password_hash, "demo-password")
    async with sessions.begin() as session:
        third = await ensure_demo_account(session, settings)
    assert (third.created, third.password_reset) == (False, False)


@pytest.mark.parametrize("env", [None, "test", "production"])
async def test_the_demo_account_is_refused_unless_lawc_env_local_is_explicit(
    sessions: async_sessionmaker[AsyncSession],
    fresh_database_url: str,
    lawc_env: pytest.MonkeyPatch,
    env: str | None,
) -> None:
    values: dict[str, Any] = {"database_url": fresh_database_url, **PRODUCTION}
    if env is None:
        lawc_env.delenv("LAWC_ENV")  # the default, production, and not declared
    else:
        values["env"] = env
    settings = Settings(_env_file=None, **values)
    assert settings.demo_credentials_allowed is False
    with pytest.raises(PermissionError, match="LAWC_ENV=local"):
        async with sessions.begin() as session:
            await ensure_demo_account(session, settings)
    assert await _accounts(sessions) == []


async def test_a_demo_account_from_a_local_database_opens_nothing_elsewhere(
    sessions: async_sessionmaker[AsyncSession],
    make_settings: "Callable[..., Settings]",
    browser: "Browser",
) -> None:
    async with sessions.begin() as session:
        await ensure_demo_account(session, make_settings(env="local"))
    login = {"email": "demo@example.com", "password": "demo-password"}
    origin = {"Origin": "https://testserver"}
    local = browser(env="local")
    assert local.post("/app/api/session", json=login, headers=origin).status_code == 200
    # The same database under any other LAWC_ENV: sign-in is refused, and the session the
    # local process started is not accepted either.
    for env in ("test", "production"):
        overrides: dict[str, Any] = {"env": env} | (PRODUCTION if env == "production" else {})
        other = browser(**overrides)
        refused = other.post("/app/api/session", json=login, headers=origin)
        assert refused.json()["type"] == "/problems/sign-in-failed", env
        other.cookies = local.cookies
        assert other.get("/app/api/session").status_code == 401, env


def test_no_request_seeds_the_demo_account() -> None:
    # Only `lawc accounts demo` calls the seed: no module of the API imports it.
    src = Path(__file__).resolve().parents[2] / "src" / "lawc"
    callers = [
        path.relative_to(src).as_posix()
        for path in src.rglob("*.py")
        if "ensure_demo_account" in path.read_text(encoding="utf-8")
    ]
    assert sorted(callers) == ["accounts/demo.py", "cli.py"]

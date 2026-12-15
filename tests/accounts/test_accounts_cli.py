"""`lawc accounts create|set-password|disable|list|demo`, the operator's account commands."""

import getpass
import io
from collections.abc import Iterator

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc import cli
from lawc.accounts.passwords import verify_password
from lawc.config import get_settings
from lawc.db.models.accounts import Account

PASSWORD = "correct horse battery"


@pytest.fixture
def cli_database(fresh_database_url: str) -> Iterator[str]:
    """Point the CLI's settings at this test's database, undone before it is dropped."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("LAWC_DATABASE_URL", fresh_database_url)
        get_settings.cache_clear()
        yield fresh_database_url
    get_settings.cache_clear()


@pytest.fixture
def typed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What the operator types at the password prompts, in order."""
    answers: list[str] = []

    def prompt(text: str = "") -> str:
        assert "password" in text.lower()
        return answers.pop(0)

    monkeypatch.setattr(getpass, "getpass", prompt)
    return answers


async def _account(sessions: async_sessionmaker[AsyncSession], email: str) -> Account:
    async with sessions() as session:
        row = await session.scalar(select(Account).where(Account.email == email))
    assert row is not None
    return row


async def test_create_reads_the_password_from_the_prompt_twice(
    cli_database: str,
    sessions: async_sessionmaker[AsyncSession],
    typed: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    typed.extend([PASSWORD, PASSWORD])
    code = await cli.main_async(
        ["accounts", "create", "--email", "Ana@Example.com", "--username", "ana",
         "--display-name", "Ana de Vries"]
    )  # fmt: skip
    out, err = capsys.readouterr()
    assert code == 0, err
    assert "ana@example.com" in out
    assert PASSWORD not in out + err
    account = await _account(sessions, "ana@example.com")
    assert (account.username, account.display_name) == ("ana", "Ana de Vries")
    assert verify_password(account.password_hash, PASSWORD)


async def test_create_refuses_prompts_that_differ_and_a_short_password(
    cli_database: str, typed: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    typed.extend([PASSWORD, PASSWORD + "x"])
    assert await cli.main_async(["accounts", "create", "--email", "ana@example.com"]) == 2
    assert "do not match" in capsys.readouterr().err
    typed.extend(["short", "short"])
    assert await cli.main_async(["accounts", "create", "--email", "ana@example.com"]) == 2
    assert "at least 12" in capsys.readouterr().err


async def test_create_reads_one_line_from_stdin_when_asked(
    cli_database: str,
    sessions: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(PASSWORD + "\n"))
    code = await cli.main_async(
        ["accounts", "create", "--email", "ana@example.com", "--password-stdin"]
    )
    assert code == 0, capsys.readouterr().err
    assert verify_password((await _account(sessions, "ana@example.com")).password_hash, PASSWORD)
    monkeypatch.setattr("sys.stdin", io.StringIO(PASSWORD + "\n"))
    code = await cli.main_async(
        ["accounts", "create", "--email", "ANA@example.com", "--password-stdin"]
    )
    assert code == 2
    assert "already" in capsys.readouterr().err


def test_there_is_no_password_flag() -> None:
    with pytest.raises(SystemExit):
        cli._parser().parse_args(["accounts", "create", "--email", "a@b.nl", "--password", "x"])


async def test_set_password_disable_and_list(
    cli_database: str,
    sessions: async_sessionmaker[AsyncSession],
    typed: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    typed.extend([PASSWORD, PASSWORD])
    await cli.main_async(["accounts", "create", "--email", "ana@example.com"])
    typed.extend(["a brand new password", "a brand new password"])
    assert await cli.main_async(["accounts", "set-password", "--email", "ana@example.com"]) == 0
    account = await _account(sessions, "ana@example.com")
    assert verify_password(account.password_hash, "a brand new password")
    capsys.readouterr()

    assert await cli.main_async(["accounts", "list"]) == 0
    out = capsys.readouterr().out
    assert "ana@example.com" in out and "email" in out.splitlines()[0]

    assert await cli.main_async(["accounts", "disable", "--email", "ana@example.com"]) == 0
    assert "disabled" in capsys.readouterr().out
    assert (await _account(sessions, "ana@example.com")).disabled_at is not None
    assert await cli.main_async(["accounts", "disable", "--email", "ana@example.com"]) == 0
    assert "already" in capsys.readouterr().out

    for command in ("set-password", "disable"):
        typed.extend([PASSWORD, PASSWORD])
        assert await cli.main_async(["accounts", command, "--email", "x@example.com"]) == 2
        assert "no account" in capsys.readouterr().err


async def test_list_says_when_there_are_none(
    cli_database: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert await cli.main_async(["accounts", "list"]) == 0
    assert "no accounts yet" in capsys.readouterr().out


async def test_demo_seeds_the_demo_account_where_local_is_explicit(
    cli_database: str,
    sessions: async_sessionmaker[AsyncSession],
    lawc_env: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    lawc_env.setenv("LAWC_ENV", "local")
    get_settings.cache_clear()
    assert await cli.main_async(["accounts", "demo"]) == 0
    out, err = capsys.readouterr()
    assert "demo@example.com" in out and "demo-password" in out
    assert "Seeded" in err
    await _account(sessions, "demo@example.com")
    assert await cli.main_async(["accounts", "demo"]) == 0
    assert "already exists" in capsys.readouterr().err


@pytest.mark.parametrize("env", [None, "test"])
async def test_demo_is_refused_unless_lawc_env_local_is_explicit(
    cli_database: str,
    lawc_env: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    env: str | None,
) -> None:
    if env is None:
        lawc_env.delenv("LAWC_ENV")
        lawc_env.setenv("LAWC_S3_ACCESS_KEY_ID", "GKaaaaaaaaaaaaaaaaaaaaaaaa")
        lawc_env.setenv("LAWC_S3_SECRET_ACCESS_KEY", "x")
        lawc_env.setenv("LAWC_WEB_CLIENT_IP_HEADER", "CF-Connecting-IP")
    get_settings.cache_clear()
    assert await cli.main_async(["accounts", "demo"]) == 2
    err = capsys.readouterr().err
    assert "won't seed the demo account" in err and "LAWC_ENV=local" in err


async def test_prune_deletes_old_sign_in_attempts_and_dead_sessions_in_batches(
    cli_database: str,
    sessions: async_sessionmaker[AsyncSession],
    capsys: pytest.CaptureFixture[str],
) -> None:
    from datetime import UTC, datetime, timedelta

    from lawc.accounts.sessions import start_session
    from lawc.db.models.accounts import AccountSession, LoginAttempt

    long_ago = datetime.now(UTC) - timedelta(days=30)
    async with sessions.begin() as session:
        account = Account(email="ana@example.com", password_hash="$argon2id$v=19$x")
        session.add(account)
        await session.flush()
        for number in range(3):
            session.add(
                LoginAttempt(
                    email=f"x{number}@example.com",
                    client_ip="10.0.0.1",
                    attempted_at=long_ago,
                    succeeded=False,
                )
            )
        await start_session(session, account_id=account.id, settings=get_settings(), now=long_ago)
    assert await cli.main_async(["accounts", "prune", "--batch", "2"]) == 0
    out = capsys.readouterr().out
    assert "3 sign-in attempts" in out and "1 session" in out
    async with sessions() as session:
        assert not (await session.scalars(select(LoginAttempt))).all()
        assert not (await session.scalars(select(AccountSession))).all()
    assert await cli.main_async(["accounts", "prune"]) == 0
    assert "nothing to prune" in capsys.readouterr().out

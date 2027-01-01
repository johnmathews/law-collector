"""Accounts in the database: creating them, passwords, sign-in and its throttling."""

import traceback
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from argon2 import PasswordHasher
from sqlalchemy import select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.accounts import passwords, service
from lawc.accounts.service import (
    AccountExistsError,
    SignInOutcome,
    UnknownAccountError,
    authenticate,
    disable_account,
    list_accounts,
    set_password,
)
from lawc.accounts.sessions import session_for, start_session
from lawc.config import Settings
from lawc.db.models.accounts import Account, LoginAttempt
from lawc.db.session import create_engine, create_session_factory

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.accounts.conftest import MakeAccount

PASSWORD = "correct horse battery"
NOW = datetime(2026, 12, 14, 17, 0, tzinfo=UTC)
IP = "203.0.113.7"


async def _attempt(
    sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    email: str = "ana@example.com",
    password: str = PASSWORD,
    *,
    ip: str = IP,
    now: Any = NOW,
) -> service.SignIn:
    return await authenticate(
        sessions, email=email, password=password, client_ip=ip, now=now, settings=settings
    )


async def _attempts(sessions: async_sessionmaker[AsyncSession]) -> list[LoginAttempt]:
    async with sessions() as session:
        return list((await session.scalars(select(LoginAttempt).order_by(LoginAttempt.id))).all())


# --- creating accounts ---------------------------------------------------------------- #


async def test_an_account_is_created_with_a_lowercase_email_and_an_argon2id_hash(
    make_account: "MakeAccount",
) -> None:
    account = await make_account(
        email="  Ana@Example.COM ", username="ana", display_name="Ana de Vries"
    )
    assert account.email == "ana@example.com"
    assert (account.username, account.display_name) == ("ana", "Ana de Vries")
    assert account.password_hash.startswith("$argon2id$")
    assert account.disabled_at is None


async def test_an_email_or_username_is_taken_once(make_account: "MakeAccount") -> None:
    await make_account(email="ana@example.com", username="ana")
    with pytest.raises(AccountExistsError, match=r"ana@example\.com"):
        await make_account(email="ANA@example.com")
    with pytest.raises(AccountExistsError, match="username ana"):
        await make_account(email="other@example.com", username="ana")


@pytest.mark.parametrize(
    ("email", "message"),
    [("", "email"), ("not-an-email", "email"), ("a@b", "email"), ("x" * 330 + "@e.nl", "long")],
)
async def test_a_bad_email_is_refused(
    make_account: "MakeAccount", email: str, message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        await make_account(email=email)


async def test_a_short_password_is_refused(make_account: "MakeAccount") -> None:
    with pytest.raises(ValueError, match="at least 12"):
        await make_account(password="too short")


async def test_set_password_changes_it_and_ends_every_session(
    make_account: "MakeAccount",
    sessions: async_sessionmaker[AsyncSession],
    make_settings: "Callable[..., Settings]",
) -> None:
    settings = make_settings()
    account = await make_account()
    async with sessions.begin() as session:
        started = await start_session(session, account_id=account.id, settings=settings, now=NOW)
        await set_password(
            session, email="ANA@example.com", password="a new long password", now=NOW
        )
    async with sessions.begin() as session:
        assert await session_for(session, started.token, settings=settings, now=NOW) is None
    assert (await _attempt(sessions, settings)).outcome is SignInOutcome.REFUSED
    signed_in = await _attempt(sessions, settings, password="a new long password")
    assert signed_in.outcome is SignInOutcome.SIGNED_IN
    with pytest.raises(UnknownAccountError):
        async with sessions.begin() as session:
            await set_password(session, email="nobody@example.com", password=PASSWORD, now=NOW)
    with pytest.raises(ValueError, match="at least"):
        async with sessions.begin() as session:
            await set_password(session, email="ana@example.com", password="short", now=NOW)


async def test_disable_refuses_sign_in_and_ends_every_session(
    make_account: "MakeAccount",
    sessions: async_sessionmaker[AsyncSession],
    make_settings: "Callable[..., Settings]",
) -> None:
    settings = make_settings()
    account = await make_account()
    async with sessions.begin() as session:
        started = await start_session(session, account_id=account.id, settings=settings, now=NOW)
        disabled = await disable_account(session, email="ana@example.com", now=NOW)
        assert disabled.already is False
    async with sessions.begin() as session:
        assert await session_for(session, started.token, settings=settings, now=NOW) is None
        again = await disable_account(session, email="ana@example.com", now=NOW)
        assert again.already is True
    with pytest.raises(UnknownAccountError):
        async with sessions.begin() as session:
            await disable_account(session, email="nobody@example.com", now=NOW)


async def test_list_accounts_counts_active_keys(
    make_account: "MakeAccount", sessions: async_sessionmaker[AsyncSession]
) -> None:
    from lawc.api.auth import create_key, revoke_key

    ana = await make_account(email="ana@example.com")
    await make_account(email="bo@example.com")
    async with sessions.begin() as session:
        await create_key(session, owner=ana.email, account_id=ana.id)
        revoked = await create_key(session, owner=ana.email, account_id=ana.id)
        await revoke_key(session, revoked.prefix)
    async with sessions() as session:
        listed = await list_accounts(session)
    assert [(a.email, a.active_keys) for a in listed] == [
        ("ana@example.com", 1),
        ("bo@example.com", 0),
    ]


# --- signing in ---------------------------------------------------------------------- #


async def test_the_right_password_signs_in_and_is_recorded(
    make_account: "MakeAccount",
    sessions: async_sessionmaker[AsyncSession],
    make_settings: "Callable[..., Settings]",
) -> None:
    account = await make_account()
    result = await _attempt(sessions, make_settings(), "  ANA@example.com")
    assert result.outcome is SignInOutcome.SIGNED_IN
    assert result.account is not None and result.account.id == account.id
    [attempt] = await _attempts(sessions)
    assert (attempt.email, attempt.client_ip, attempt.succeeded) == ("ana@example.com", IP, True)
    assert attempt.attempted_at == NOW


async def test_wrong_password_unknown_email_and_disabled_account_answer_alike(
    make_account: "MakeAccount",
    sessions: async_sessionmaker[AsyncSession],
    make_settings: "Callable[..., Settings]",
) -> None:
    settings = make_settings()
    await make_account(email="ana@example.com")
    await make_account(email="off@example.com")
    async with sessions.begin() as session:
        await disable_account(session, email="off@example.com", now=NOW)
    results = [
        await _attempt(sessions, settings, "ana@example.com", "wrong password!"),
        await _attempt(sessions, settings, "nobody@example.com", PASSWORD),
        await _attempt(sessions, settings, "off@example.com", PASSWORD),
    ]
    assert {(r.outcome, r.account, r.retry_after) for r in results} == {
        (SignInOutcome.REFUSED, None, None)
    }
    assert [a.succeeded for a in await _attempts(sessions)] == [False, False, False]


async def test_an_unknown_email_still_runs_a_password_check(
    sessions: async_sessionmaker[AsyncSession],
    make_settings: "Callable[..., Settings]",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The time an answer takes must not tell whether the email has an account.
    dummies: list[str] = []
    real = passwords.verify_dummy

    def spy(password: str) -> bool:
        dummies.append(password)
        return real(password)

    monkeypatch.setattr(passwords, "verify_dummy", spy)
    result = await _attempt(sessions, make_settings(), "nobody@example.com", "a guess at it")
    assert result.outcome is SignInOutcome.REFUSED
    assert dummies == ["a guess at it"]


async def test_a_weak_hash_is_replaced_at_the_next_sign_in(
    make_account: "MakeAccount",
    sessions: async_sessionmaker[AsyncSession],
    make_settings: "Callable[..., Settings]",
) -> None:
    account = await make_account()
    weak = PasswordHasher(time_cost=1, memory_cost=8 * 1024, parallelism=1).hash(PASSWORD)
    async with sessions.begin() as session:
        row = await session.get(Account, account.id)
        assert row is not None
        row.password_hash = weak
    assert (await _attempt(sessions, make_settings())).outcome is SignInOutcome.SIGNED_IN
    async with sessions() as session:
        row = await session.get(Account, account.id)
        assert row is not None
        assert row.password_hash != weak
        assert not passwords.needs_rehash(row.password_hash)


async def test_failures_for_one_email_throttle_it_before_the_password_is_checked(
    make_account: "MakeAccount",
    sessions: async_sessionmaker[AsyncSession],
    make_settings: "Callable[..., Settings]",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = make_settings(account_login_max_failures=3, account_login_window_seconds=900)
    await make_account()
    for minute in range(3):
        result = await _attempt(
            sessions, settings, password="wrong password!", now=NOW + timedelta(minutes=minute)
        )
        assert result.outcome is SignInOutcome.REFUSED

    def no_check(*_: Any) -> bool:
        raise AssertionError("a throttled attempt must not check the password")

    monkeypatch.setattr(passwords, "verify_password", no_check)
    monkeypatch.setattr(passwords, "verify_dummy", no_check)
    # Even the right password is refused: the oldest failure (at NOW) leaves the window
    # at NOW + 15 minutes, 12 minutes from NOW + 3.
    later = NOW + timedelta(minutes=3)
    throttled = await _attempt(sessions, settings, now=later)
    assert throttled.outcome is SignInOutcome.THROTTLED
    assert throttled.retry_after == 12 * 60
    # Another email from the same address is not throttled by this one's failures.
    monkeypatch.undo()
    other = await _attempt(sessions, settings, "bo@example.com", now=later)
    assert other.outcome is SignInOutcome.REFUSED
    # Throttled attempts are not recorded, so they do not extend the lock.
    assert len(await _attempts(sessions)) == 4
    after = await _attempt(sessions, settings, now=NOW + timedelta(minutes=15))
    assert after.outcome is SignInOutcome.SIGNED_IN


async def test_a_successful_sign_in_clears_the_emails_failures(
    make_account: "MakeAccount",
    sessions: async_sessionmaker[AsyncSession],
    make_settings: "Callable[..., Settings]",
) -> None:
    settings = make_settings(account_login_max_failures=3)
    await make_account()
    for _ in range(2):
        await _attempt(sessions, settings, password="wrong password!")
    assert (await _attempt(sessions, settings)).outcome is SignInOutcome.SIGNED_IN
    for _ in range(2):
        await _attempt(
            sessions, settings, password="wrong password!", now=NOW + timedelta(seconds=1)
        )
    later = NOW + timedelta(seconds=2)
    assert (await _attempt(sessions, settings, now=later)).outcome is SignInOutcome.SIGNED_IN


async def test_failures_from_one_address_throttle_every_email_from_it(
    make_account: "MakeAccount",
    sessions: async_sessionmaker[AsyncSession],
    make_settings: "Callable[..., Settings]",
) -> None:
    settings = make_settings(account_login_max_failures=5, account_login_ip_max_failures=3)
    await make_account()
    for number in range(3):
        await _attempt(sessions, settings, f"guess{number}@example.com", "wrong password!")
    throttled = await _attempt(sessions, settings)
    assert throttled.outcome is SignInOutcome.THROTTLED
    assert throttled.retry_after == 900
    # The same email from another address signs in.
    elsewhere = await _attempt(sessions, settings, ip="198.51.100.1")
    assert elsewhere.outcome is SignInOutcome.SIGNED_IN


async def test_the_demo_login_is_refused_unless_lawc_env_local_is_explicit(
    sessions: async_sessionmaker[AsyncSession],
    make_settings: "Callable[..., Settings]",
) -> None:
    from lawc.accounts.demo import ensure_demo_account

    local = make_settings(env="local")
    async with sessions.begin() as session:
        await ensure_demo_account(session, local)
    login = ("demo@example.com", "demo-password")
    assert (await _attempt(sessions, local, *login)).outcome is SignInOutcome.SIGNED_IN
    for env in ("test", "production"):
        overrides: dict[str, Any] = {"env": env}
        if env == "production":
            overrides |= {
                "s3_access_key_id": "GKaaaaaaaaaaaaaaaaaaaaaaaa",
                "s3_secret_access_key": "x",
                "web_client_ip_header": "CF-Connecting-IP",
            }
        refused = await _attempt(sessions, make_settings(**overrides), *login)
        assert refused.outcome is SignInOutcome.REFUSED, env


async def test_the_demo_email_is_recognised_however_the_setting_is_written(
    sessions: async_sessionmaker[AsyncSession],
    make_settings: "Callable[..., Settings]",
) -> None:
    from lawc.accounts.demo import ensure_demo_account

    local = make_settings(env="local", demo_email=" Demo@Example.COM ")
    async with sessions.begin() as session:
        demo = await ensure_demo_account(session, local)
    assert demo.email == "demo@example.com"
    login = ("demo@example.com", "demo-password")
    assert (await _attempt(sessions, local, *login)).outcome is SignInOutcome.SIGNED_IN
    other = make_settings(env="test", demo_email=" Demo@Example.COM ")
    assert (await _attempt(sessions, other, *login)).outcome is SignInOutcome.REFUSED


@pytest.mark.parametrize("held", ["ana@example.com", IP])
async def test_a_sign_in_that_cannot_start_is_named_without_what_was_typed(
    held: str, fresh_database_url: str, sessions: async_sessionmaker[AsyncSession]
) -> None:
    settings = Settings(_env_file=None, database_url=fresh_database_url)
    space = service._EMAIL_LOCKS if "@" in held else service._CLIENT_LOCKS
    impatient = create_engine(settings, connect_args={"options": "-c lock_timeout=100"})
    try:
        async with sessions() as other:
            await other.execute(
                text("SELECT pg_advisory_xact_lock(:space, hashtext(:key))"),
                {"space": space, "key": held},
            )
            with pytest.raises(OperationalError) as caught:
                await _attempt(create_session_factory(impatient), settings)
    finally:
        await impatient.dispose()
    logged = "".join(traceback.format_exception(caught.value))
    assert "pg_advisory_xact_lock" in logged
    assert held not in logged

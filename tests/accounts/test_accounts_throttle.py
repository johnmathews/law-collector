"""Sign-in under load: atomic throttling, bounded hashing, the throttle keys, and pruning."""

import asyncio
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import psycopg
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.accounts import passwords, service
from lawc.accounts.service import (
    SignInOutcome,
    authenticate,
    client_key,
    prune,
    sweep_if_due,
)
from lawc.accounts.sessions import end_session, start_session
from lawc.config import Settings
from lawc.db.models.accounts import AccountSession, LoginAttempt

if TYPE_CHECKING:
    from collections.abc import Callable

    from tests.accounts.conftest import MakeAccount

PASSWORD = "correct horse battery"
WRONG = "wrong password!"
NOW = datetime(2026, 12, 14, 17, 0, tzinfo=UTC)
IP = "203.0.113.7"


async def _attempt(
    sessions: async_sessionmaker[AsyncSession],
    settings: Settings,
    email: str = "ana@example.com",
    password: str = PASSWORD,
    *,
    ip: str = IP,
    now: datetime = NOW,
) -> service.SignIn:
    return await authenticate(
        sessions, email=email, password=password, client_ip=ip, now=now, settings=settings
    )


async def _count(sessions: async_sessionmaker[AsyncSession], model: Any) -> int:
    async with sessions() as session:
        return int(await session.scalar(select(func.count()).select_from(model)) or 0)


# --- the throttle keys ------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("address", "key"),
    [
        ("203.0.113.7", "203.0.113.7"),
        ("2001:db8:1:2::1", "2001:db8:1:2::/64"),
        ("2001:DB8:1:2:ffff:eeee:dddd:5", "2001:db8:1:2::/64"),
        ("::ffff:203.0.113.7", "203.0.113.7"),
        ("testclient", "testclient"),
        (" 203.0.113.7 ", "203.0.113.7"),
    ],
)
def test_an_ipv6_client_is_throttled_by_its_64_network(address: str, key: str) -> None:
    assert client_key(address) == key


async def test_addresses_in_one_ipv6_64_share_a_count(
    make_account: "MakeAccount",
    sessions: async_sessionmaker[AsyncSession],
    make_settings: "Callable[..., Settings]",
) -> None:
    settings = make_settings(account_login_ip_max_failures=2)
    await make_account()
    await _attempt(sessions, settings, "a@example.com", WRONG, ip="2001:db8:1:2::1")
    await _attempt(sessions, settings, "b@example.com", WRONG, ip="2001:db8:1:2::2")
    throttled = await _attempt(sessions, settings, ip="2001:db8:1:2::3")
    assert throttled.outcome is SignInOutcome.THROTTLED
    elsewhere = await _attempt(sessions, settings, ip="2001:db8:1:3::1")
    assert elsewhere.outcome is SignInOutcome.SIGNED_IN


# --- targeted lockout ------------------------------------------------------------------- #


async def test_failures_from_one_address_do_not_lock_the_owner_out_elsewhere(
    make_account: "MakeAccount",
    sessions: async_sessionmaker[AsyncSession],
    make_settings: "Callable[..., Settings]",
) -> None:
    settings = make_settings(account_login_max_failures=3)
    await make_account()
    for _ in range(3):
        await _attempt(sessions, settings, password=WRONG, ip="198.51.100.66")
    attacker = await _attempt(sessions, settings, ip="198.51.100.66")
    assert attacker.outcome is SignInOutcome.THROTTLED
    owner = await _attempt(sessions, settings, ip="203.0.113.7")
    assert owner.outcome is SignInOutcome.SIGNED_IN


async def test_failures_from_many_addresses_throttle_the_email_at_a_higher_limit(
    make_account: "MakeAccount",
    sessions: async_sessionmaker[AsyncSession],
    make_settings: "Callable[..., Settings]",
) -> None:
    settings = make_settings(account_login_max_failures=3, account_login_email_max_failures=4)
    await make_account()
    for number in range(4):
        await _attempt(sessions, settings, password=WRONG, ip=f"198.51.100.{number}")
    throttled = await _attempt(sessions, settings, ip="203.0.113.99")
    assert throttled.outcome is SignInOutcome.THROTTLED
    assert throttled.retry_after == 900


# --- a burst ------------------------------------------------------------------------------ #


async def test_a_parallel_burst_gets_no_more_guesses_than_the_limit(
    make_account: "MakeAccount",
    sessions: async_sessionmaker[AsyncSession],
    make_settings: "Callable[..., Settings]",
) -> None:
    settings = make_settings(account_login_max_failures=3, account_password_hash_concurrency=4)
    await make_account()
    results = await asyncio.gather(
        *(_attempt(sessions, settings, password=WRONG) for _ in range(12))
    )
    outcomes = sorted(result.outcome.value for result in results)
    assert outcomes.count(SignInOutcome.REFUSED.value) == 3
    assert outcomes.count(SignInOutcome.THROTTLED.value) == 9
    assert await _count(sessions, LoginAttempt) == 3


async def test_password_hashing_runs_at_most_the_configured_number_at_once(
    make_account: "MakeAccount",
    sessions: async_sessionmaker[AsyncSession],
    make_settings: "Callable[..., Settings]",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = make_settings(account_password_hash_concurrency=2)
    await make_account()
    running = 0
    peak = 0
    guard = threading.Lock()

    def slow(password_hash: str, password: str) -> bool:
        nonlocal running, peak
        with guard:
            running += 1
            peak = max(peak, running)
        time.sleep(0.05)
        with guard:
            running -= 1
        return False

    monkeypatch.setattr(passwords, "verify_password", slow)
    await asyncio.gather(
        *(_attempt(sessions, settings, password=WRONG, ip=f"198.51.100.{n}") for n in range(6))
    )
    assert peak == 2


async def test_the_password_is_checked_with_no_transaction_open(
    make_account: "MakeAccount",
    sessions: async_sessionmaker[AsyncSession],
    make_settings: "Callable[..., Settings]",
    fresh_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await make_account()
    open_during_check: list[int] = []
    real = passwords.verify_password
    url = fresh_database_url.replace("postgresql+psycopg://", "postgresql://")

    def spy(password_hash: str, password: str) -> bool:
        with psycopg.connect(url) as conn:
            row = conn.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                "AND pid <> pg_backend_pid() AND state LIKE 'idle in transaction%'"
            ).fetchone()
        open_during_check.append(row[0] if row else -1)
        return real(password_hash, password)

    monkeypatch.setattr(passwords, "verify_password", spy)
    result = await _attempt(sessions, make_settings())
    assert result.outcome is SignInOutcome.SIGNED_IN
    assert open_during_check == [0]


# --- pruning -------------------------------------------------------------------------------- #


async def test_signing_in_prunes_old_attempts_and_the_accounts_dead_sessions(
    make_account: "MakeAccount",
    sessions: async_sessionmaker[AsyncSession],
    make_settings: "Callable[..., Settings]",
) -> None:
    settings = make_settings()
    account = await make_account()
    await _attempt(sessions, settings, password=WRONG)
    await _attempt(sessions, settings, "other@example.com", WRONG, ip="198.51.100.1")
    async with sessions.begin() as session:
        old = await start_session(session, account_id=account.id, settings=settings, now=NOW)
        live = await start_session(session, account_id=account.id, settings=settings, now=NOW)
        await end_session(session, old.token, now=NOW)
    later = NOW + timedelta(minutes=16)
    result = await _attempt(sessions, settings, now=later)
    assert result.outcome is SignInOutcome.SIGNED_IN
    async with sessions() as session:
        attempts = list(await session.scalars(select(LoginAttempt.email)))
        kept = set(await session.scalars(select(AccountSession.id)))
    # This email's old failure is gone; another email's from another address waits for
    # a sweep.
    assert sorted(attempts) == ["ana@example.com", "other@example.com"]
    assert kept == {live.session_id}


async def test_prune_deletes_old_attempts_and_dead_sessions_in_bounded_batches(
    make_account: "MakeAccount",
    sessions: async_sessionmaker[AsyncSession],
    make_settings: "Callable[..., Settings]",
) -> None:
    settings = make_settings(web_session_idle_hours=1)
    account = await make_account()
    for number in range(5):
        await _attempt(sessions, settings, f"x{number}@example.com", WRONG, ip=f"10.0.0.{number}")
    async with sessions.begin() as session:
        idle = await start_session(session, account_id=account.id, settings=settings, now=NOW)
        live = await start_session(
            session, account_id=account.id, settings=settings, now=NOW + timedelta(minutes=50)
        )
    later = NOW + timedelta(minutes=70)
    async with sessions.begin() as session:
        first = await prune(session, now=later, settings=settings, limit=3)
    assert (first.attempts, first.sessions) == (3, 1)
    async with sessions.begin() as session:
        second = await prune(session, now=later, settings=settings, limit=3)
    assert (second.attempts, second.sessions) == (2, 0)
    assert await _count(sessions, LoginAttempt) == 0
    async with sessions() as session:
        assert set(await session.scalars(select(AccountSession.id))) == {live.session_id}
    assert idle.session_id != live.session_id


async def test_the_global_sweep_runs_at_most_once_per_interval(
    sessions: async_sessionmaker[AsyncSession],
    make_settings: "Callable[..., Settings]",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = make_settings()
    monkeypatch.setattr(service, "_next_sweep", 0.0)
    clock = [1000.0]
    monkeypatch.setattr(service, "_monotonic", lambda: clock[0])
    await _attempt(sessions, settings, "x@example.com", WRONG, ip="10.0.0.1")
    later = NOW + timedelta(hours=1)
    assert await sweep_if_due(sessions, now=later, settings=settings) is not None
    await _attempt(sessions, settings, "y@example.com", WRONG, ip="10.0.0.2")
    assert await sweep_if_due(sessions, now=later, settings=settings) is None
    assert await _count(sessions, LoginAttempt) == 1
    clock[0] += service.SWEEP_INTERVAL_SECONDS
    swept = await sweep_if_due(sessions, now=later, settings=settings)
    assert swept is not None and swept.attempts == 1


async def test_a_password_changed_while_it_was_checked_refuses_the_sign_in(
    make_account: "MakeAccount",
    sessions: async_sessionmaker[AsyncSession],
    make_settings: "Callable[..., Settings]",
    fresh_database_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await make_account()
    real = passwords.verify_password
    url = fresh_database_url.replace("postgresql+psycopg://", "postgresql://")

    def changed_meanwhile(password_hash: str, password: str) -> bool:
        with psycopg.connect(url) as conn:
            conn.execute(
                "UPDATE account SET password_hash = %s",
                (passwords.hash_password("another long password"),),
            )
        return real(password_hash, password)

    monkeypatch.setattr(passwords, "verify_password", changed_meanwhile)
    result = await _attempt(sessions, make_settings())
    assert result.outcome is SignInOutcome.REFUSED
    async with sessions() as session:
        assert list(await session.scalars(select(LoginAttempt.succeeded))) == [False]

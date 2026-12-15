"""Password hashing with argon2id (argon2-cffi), and the rules for a new password.

A hash is a PHC string (`$argon2id$v=19$m=65536,t=3,p=4$<salt>$<hash>`) that carries its
own parameters and salt, so the parameters can rise later: `needs_rehash` says when a
stored hash was made with weaker ones, and a successful sign-in replaces it. The
parameters are argon2-cffi's defaults, RFC 9106's low-memory profile.

`verify_dummy` runs one full verification against a fixed hash, so a sign-in for an
email with no account takes as long as one with a wrong password.

Each hash takes tens of milliseconds and 64 MiB. `run_bounded` runs one in a worker
thread, at most `LAWC_ACCOUNT_PASSWORD_HASH_CONCURRENCY` at once per process (per event
loop), so a burst of sign-ins queues instead of taking every CPU and thread from `/v1`.
"""

import asyncio
import secrets
import weakref
from collections.abc import Callable
from functools import cache
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

HASHER = PasswordHasher()

MIN_PASSWORD_LENGTH = 12
# argon2 takes any length; the bound keeps a request from making it hash megabytes.
MAX_PASSWORD_LENGTH = 1024


def check_new_password(password: str) -> None:
    """Raise ValueError when `password` may not be set as an account's password."""
    if len(password) < MIN_PASSWORD_LENGTH:
        msg = f"a password must be at least {MIN_PASSWORD_LENGTH} characters long"
        raise ValueError(msg)
    if len(password) > MAX_PASSWORD_LENGTH:
        msg = f"a password must be at most {MAX_PASSWORD_LENGTH} characters long"
        raise ValueError(msg)


def hash_password(password: str, *, check: bool = True) -> str:
    """The argon2id hash of `password`. Only the demo seed passes `check=False`."""
    if check:
        check_new_password(password)
    return HASHER.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    """Whether `password` matches the hash; False for a damaged hash too."""
    try:
        return HASHER.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


def needs_rehash(password_hash: str) -> bool:
    """Whether the hash was made with other parameters than `HASHER`'s, or is damaged."""
    try:
        return HASHER.check_needs_rehash(password_hash)
    except (InvalidHashError, ValueError):
        return True


@cache
def _dummy_hash() -> str:
    return HASHER.hash(secrets.token_urlsafe(32))


def verify_dummy(password: str) -> bool:
    """Verify `password` against a hash no password matches: always False, at full cost."""
    verify_password(_dummy_hash(), password)
    return False


_SLOTS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, tuple[int, asyncio.Semaphore]]" = (
    weakref.WeakKeyDictionary()
)


def _slot(limit: int) -> asyncio.Semaphore:
    """This event loop's semaphore of `limit` hashing slots."""
    loop = asyncio.get_running_loop()
    held = _SLOTS.get(loop)
    if held is None or held[0] != limit:
        held = (limit, asyncio.Semaphore(limit))
        _SLOTS[loop] = held
    return held[1]


async def run_bounded[T](limit: int, function: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run a hashing function in a worker thread, at most `limit` at once."""
    async with _slot(limit):
        return await asyncio.to_thread(function, *args, **kwargs)

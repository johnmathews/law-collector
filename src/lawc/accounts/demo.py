"""The local demo account: the standard demo login, signing in to the web app.

`lawc accounts demo` seeds it, and nothing else: a request never creates it. Like the demo
API key (`lawc.api.auth.ensure_demo_key`), it exists only where LAWC_ENV=local was set
explicitly (`Settings.demo_credentials_allowed`), and the API refuses its sign-in and its
sessions anywhere else, so a demo row in a restored local database opens nothing.
"""

import asyncio
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.accounts import passwords
from lawc.accounts.emails import normalise_email
from lawc.accounts.service import account_by_email
from lawc.api.auth import DEMO_PREFIX, demo_key_refusal, ensure_demo_key
from lawc.config import Settings
from lawc.db.models.accounts import Account
from lawc.db.models.api import ApiKey

DEMO_DISPLAY_NAME = "Demo"


@dataclass(frozen=True, slots=True)
class DemoAccount:
    """The demo account after `ensure_demo_account`: whether this call created it or
    reset its password, and whether it is disabled."""

    created: bool
    password_reset: bool
    email: str
    username: str | None
    disabled_at: datetime | None


async def ensure_demo_account(session: AsyncSession, settings: Settings) -> DemoAccount:
    """Seed the demo account and link the demo API key to it, in the caller's transaction.

    Idempotent: an existing account is left as it is, except that a password other than
    the demo password is set back to it, so the printed login works. A disabled demo
    account stays disabled. Raises PermissionError unless LAWC_ENV=local was set
    explicitly.
    """
    reason = demo_key_refusal(settings)
    if reason is not None:
        msg = f"the demo account exists only where LAWC_ENV=local is set; here {reason}"
        raise PermissionError(msg)
    email = normalise_email(settings.demo_email)
    password = settings.demo_password.get_secret_value()
    password_hash = await asyncio.to_thread(passwords.hash_password, password, check=False)
    created = await session.scalar(
        pg_insert(Account)
        .values(
            email=email,
            username=settings.demo_username or None,
            display_name=DEMO_DISPLAY_NAME,
            password_hash=password_hash,
        )
        .on_conflict_do_nothing()
        .returning(Account.id)
    )
    account = await account_by_email(session, email, for_update=True)
    if account is None:  # pragma: no cover - inserted above, or already there
        msg = "the demo account is missing right after seeding it"
        raise RuntimeError(msg)
    reset = False
    if created is None and not await asyncio.to_thread(
        passwords.verify_password, account.password_hash, password
    ):
        account.password_hash = password_hash
        reset = True
    await ensure_demo_key(session, settings)
    await session.execute(
        update(ApiKey)
        .where(ApiKey.prefix == DEMO_PREFIX, ApiKey.account_id.is_(None))
        .values(account_id=account.id)
    )
    await session.flush()
    return DemoAccount(
        created=created is not None,
        password_reset=reset,
        email=account.email,
        username=account.username,
        disabled_at=account.disabled_at,
    )

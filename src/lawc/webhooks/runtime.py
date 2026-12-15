"""What the webhook jobs use: the database, the registry, the signing key and the guard.

`WebhookRuntime.from_settings` builds the one the worker uses; tests build their own with
a scripted receiver (`transport`), a fake resolver and a clock they move. The worker
passes it to `lawc.runs.jobs.create_app(..., webhooks=...)`.
"""

import random
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Self

import httpx2
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.collectors.registry import Registry
from lawc.config import Settings
from lawc.webhooks.signing import SigningKey, signing_key_from_settings
from lawc.webhooks.targets import Resolver, system_resolver


def utc_now() -> datetime:
    return datetime.now(UTC)


def local_allowed(settings: Settings) -> bool:
    """Whether LAWC_ENV=local was set explicitly: only then may webhooks use plain http or,
    when asked, private addresses. A missing LAWC_ENV counts as not local."""
    return settings.env_declared and settings.env == "local"


@dataclass(frozen=True, slots=True)
class WebhookRuntime:
    """The services webhook dispatch and delivery need."""

    session_factory: async_sessionmaker[AsyncSession]
    registry: Registry
    signing_key: SigningKey
    allow_http: bool = False
    allow_private: bool = False
    # All of one attempt, resolving the name included (docs/webhooks.md §4).
    timeout: float = 10.0
    resolver: Resolver = system_resolver
    # None: the network. Tests pass an httpx2.MockTransport.
    transport: httpx2.AsyncBaseTransport | None = None
    clock: Callable[[], datetime] = utc_now
    rng: random.Random = field(default_factory=random.SystemRandom)

    @classmethod
    def from_settings(
        cls,
        settings: Settings,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        registry: Registry,
    ) -> Self:
        """The worker's runtime. Raises SigningKeyRefusedError when the process must not
        sign (a missing or local-only key without LAWC_ENV=local set explicitly)."""
        local = local_allowed(settings)
        return cls(
            session_factory=session_factory,
            registry=registry,
            signing_key=signing_key_from_settings(settings),
            allow_http=local,
            allow_private=local and settings.webhook_allow_private_targets,
            timeout=settings.webhook_timeout_seconds,
        )

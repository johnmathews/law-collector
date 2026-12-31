"""Make the daily email, and send it."""

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime

import httpx2
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.collectors.registry import RegisteredSource
from lawc.config import Settings
from lawc.digest.collect import collect
from lawc.digest.facts import day_before
from lawc.digest.grafana import PAUSE_SECONDS, read_alerts
from lawc.digest.jobs import moment_of
from lawc.digest.render import html, text
from lawc.digest.send import Mailbox, send
from lawc.digest.view import Email, build

log = logging.getLogger("lawc.digest")


def _utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass
class DigestService:
    """What the daily email needs: the tables, the sources and the settings."""

    settings: Settings
    sessions: async_sessionmaker[AsyncSession]
    sources: Iterable[RegisteredSource]
    transport: httpx2.AsyncBaseTransport | None = None
    """For tests: answers in place of Grafana and the mail service."""
    clock: Callable[[], datetime] = _utcnow
    pause: float = PAUSE_SECONDS

    async def make(self, at: datetime) -> Email:
        """The email about the day before `at`."""
        since = day_before(at)
        alerts = await read_alerts(
            self.settings.digest_grafana_url,
            since,
            at,
            now=self.clock(),
            transport=self.transport,
            pause=self.pause,
        )
        facts = await collect(
            self.sessions,
            self.sources,
            alerts,
            since,
            at,
            healer_enabled=self.settings.healer_enabled,
            clock=self.clock,
        )
        return build(facts)

    async def deliver(self, day: date) -> None:
        """Make the email of `day` and send it. Raises when it was not sent."""
        email = await self.make(moment_of(day))
        mailbox = Mailbox(
            self.settings.digest_resend_api_key, self.settings.digest_from, self.settings.digest_to
        )
        content = (email.subject, html(email), text(email))
        await send(mailbox, day, *content, transport=self.transport)
        log.info("daily email sent", extra={"day": day.isoformat(), "title": email.title})

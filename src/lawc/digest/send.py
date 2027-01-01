"""Hand the daily email to Resend (docs/daily-email.md section 5).

The API key can only send, from one domain. Neither it nor the recipient is in an error: Resend
quotes addresses in its messages, so an error holds the status and the name of the problem only.
"""

import asyncio
import hashlib
import re
from dataclasses import dataclass
from datetime import date

import httpx2
from pydantic import SecretStr

URL = "https://api.resend.com/emails"
TIMEOUT_SECONDS = 20.0
_PROBLEM = re.compile(r"[a-z_]{1,60}")


class SendError(RuntimeError):
    """The mail service did not take the email."""


@dataclass(frozen=True, slots=True)
class Mailbox:
    """Who sends the email, to whom, and the key for it."""

    key: SecretStr
    sender: str
    recipient: str


def idempotency_key(day: date, subject: str, html: str, text: str) -> str:
    """The same for the same email of the same day: Resend then sends it once in 24 hours.

    The content is in it on purpose. Resend refuses another content under a used key, and does
    not say whether a request that failed uses its key up. So a refusal would not tell whether the
    owner has the email. This way an email can come twice, and never silently not at all."""
    content = hashlib.sha256("\0".join((subject, html, text)).encode()).hexdigest()
    return f"lawc-digest-{day.isoformat()}-{content[:32]}"


def _problem(answer: httpx2.Response) -> str:
    try:
        name = answer.json()["name"]
    except (ValueError, LookupError, TypeError):
        return "no name"
    return name if isinstance(name, str) and _PROBLEM.fullmatch(name) else "no name"


async def send(
    mailbox: Mailbox,
    day: date,
    subject: str,
    html: str,
    text: str,
    *,
    transport: httpx2.AsyncBaseTransport | None = None,
) -> None:
    """Send it, or raise SendError."""
    async with httpx2.AsyncClient(
        transport=transport, timeout=TIMEOUT_SECONDS, follow_redirects=False
    ) as client:
        try:
            async with asyncio.timeout(TIMEOUT_SECONDS):
                answer = await client.post(
                    URL,
                    headers={
                        "Authorization": f"Bearer {mailbox.key.get_secret_value()}",
                        "Idempotency-Key": idempotency_key(day, subject, html, text),
                        "User-Agent": "law-collector",
                    },
                    json={
                        "from": mailbox.sender,
                        "to": [mailbox.recipient],
                        "subject": subject,
                        "html": html,
                        "text": text,
                    },
                )
        except (httpx2.HTTPError, TimeoutError, OSError, ValueError) as error:
            msg = f"the mail service did not answer: {type(error).__name__}"
            raise SendError(msg) from None
    if not answer.is_success:
        msg = f"the mail service refused the email: HTTP {answer.status_code}, {_problem(answer)}"
        raise SendError(msg)

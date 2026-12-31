"""Handing the email to the mail service."""

import json
from datetime import date

import httpx2
import pytest
from pydantic import SecretStr

from lawc.digest.send import Mailbox, SendError, idempotency_key, send

DAY = date(2026, 12, 29)
KEY = "re_not_a_real_key"
TO = "owner@example.test"
MAILBOX = Mailbox(SecretStr(KEY), "law-collector <daily@example.test>", TO)


async def _send(answer: httpx2.Response | Exception) -> list[httpx2.Request]:
    seen: list[httpx2.Request] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        seen.append(request)
        if isinstance(answer, Exception):
            raise answer
        return answer

    await send(MAILBOX, DAY, "subject", "<p>x</p>", "x", transport=httpx2.MockTransport(handle))
    return seen


async def test_the_request_is_what_resend_asks_for() -> None:
    (request,) = await _send(httpx2.Response(200, json={"id": "1"}))
    assert (request.method, str(request.url)) == ("POST", "https://api.resend.com/emails")
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert request.headers["user-agent"] == "law-collector"
    assert request.headers["idempotency-key"] == idempotency_key(DAY, "subject", "<p>x</p>", "x")
    assert json.loads(request.content) == {
        "from": MAILBOX.sender,
        "to": [TO],
        "subject": "subject",
        "html": "<p>x</p>",
        "text": "x",
    }


def test_the_same_email_has_the_same_key_and_another_has_not() -> None:
    first = idempotency_key(DAY, "a", "b", "c")
    assert first == idempotency_key(DAY, "a", "b", "c") and len(first) <= 256
    assert first != idempotency_key(DAY, "a", "b", "d")
    assert first != idempotency_key(date(2026, 12, 30), "a", "b", "c")


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        (
            httpx2.Response(403, json={"name": "validation_error", "message": f"only to {TO}"}),
            "HTTP 403, validation_error",
        ),
        (httpx2.Response(500, text=f"<html>{TO}</html>"), "HTTP 500, no name"),
        (httpx2.Response(422, json={"name": f"not to {TO}"}), "HTTP 422, no name"),
        (httpx2.Response(302, headers={"location": "https://x.test"}), "HTTP 302"),
        (httpx2.ConnectTimeout(f"no answer for {KEY}"), "did not answer: ConnectTimeout"),
    ],
)
async def test_an_error_says_why_without_the_key_or_an_address(
    answer: httpx2.Response | Exception, said: str
) -> None:
    with pytest.raises(SendError) as caught:
        await _send(answer)
    assert said in str(caught.value)
    assert KEY not in str(caught.value) and TO not in str(caught.value)
    # A traceback in the log would print the first error too.
    assert caught.value.__context__ is None or caught.value.__suppress_context__


def test_the_key_is_not_shown() -> None:
    assert KEY not in repr(MAILBOX)

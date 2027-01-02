"""Ask Jev, the classifier of TypeSafe AI, what a document is about (ADR-0024).

One request asks for all topics: a yes/no question for each, and one multiple-choice question.
The words of the questions, the model and the length of the text are those of the test that Jev
passed (docs/research/law-topics.md, section 8). `QUESTIONS_VERSION` names them, and is stored with
each answer.

An error never holds the key, the text or the service's own words.
"""

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from types import TracebackType
from typing import Annotated, Any, Self

import httpx2
from pydantic import BaseModel, Field, SecretStr, ValidationError

from lawc.fetch.keys import SHORTEST, PortalKey
from lawc.logging import quiet_http
from lawc.topics.model import TOPICS
from lawc.topics.rule import Answer

URL = "https://api.typesafe.ai/v1/systemone"
MODEL = "jev-1.16.0"
"""Pinned: another version gives other probabilities, and needs the test again."""
TEXT_CHARACTERS = 3500
TIMEOUT_SECONDS = 90.0
DOLLARS_PER_TOKEN = 0.042 / 1_000_000
"""TypeSafe's list price of `jev-1.16.0` on 2027-01-01. Its answers are free."""
MOST_TOKENS = 64_000
"""Of one request: the service refuses a longer one."""
QUESTION_TOKENS = 4000
"""For what is the same in each request, rounded up: an empty text took about 3,300."""
TRIES = 6
LONGEST_WAIT_SECONDS = 60.0

_MAIN = "main"
_NONE = "None of these"
_RULE = (
    "Judge by what the document is about, not by the body that wrote it, the procedure it is part "
    "of, or what it mentions in passing."
)
_ID_BY_NAME = {topic.en: topic.id for topic in TOPICS}
_STOP = frozenset({401, 402, 403})
_REFUSED = frozenset({400, 413, 422})
_NOT_SENT = (
    httpx2.ConnectError,
    httpx2.ConnectTimeout,
    httpx2.PoolTimeout,
    httpx2.LocalProtocolError,
)


class JevError(RuntimeError):
    """No answer for this document."""

    def __init__(self, message: str, *, lost_tokens: int = 0) -> None:
        super().__init__(message)
        self.lost_tokens = lost_tokens
        """What may have been paid for without an answer that can be used."""


class JevStoppedError(JevError):
    """The key is refused, the credit is gone or another model answers: no other document gets an
    answer either."""


class JevRefusedError(JevError):
    """The service works, and does not take this request."""


class JevBusyError(JevError):
    """The service is over its limit, overloaded or out of reach: ask again later."""


@dataclass(frozen=True, slots=True)
class JevAnswer:
    """Jev's answer, and what was read for it."""

    answer: Answer
    input_tokens: int
    lost_tokens: int = 0
    """What earlier tries of the same question may have cost."""


def _questions() -> dict[str, dict[str, Any]]:
    questions: dict[str, dict[str, Any]] = {
        topic.id: {
            "type": "noul",
            "instructions": "Is this legal document really about the topic "
            f"'{topic.en} ({topic.covers})'? {_RULE}",
        }
        for topic in TOPICS
    }
    questions[_MAIN] = {
        "type": "choice",
        "instructions": f"Under which topic would a reader look for this legal document? {_RULE}",
        "criteria": {topic.en: topic.covers for topic in TOPICS}
        | {_NONE: "No topic in the list fits"},
    }
    return questions


QUESTIONS = _questions()
QUESTIONS_VERSION = hashlib.sha256(
    json.dumps([MODEL, TEXT_CHARACTERS, QUESTIONS]).encode()
).hexdigest()[:12]

_Probability = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]


class _Noul(BaseModel):
    noul: _Probability


class _Choice(BaseModel):
    choice: str
    probabilities: dict[str, _Probability]


class _Usage(BaseModel):
    input_tokens: int = Field(ge=0)


class _Body(BaseModel):
    model: str
    answers: dict[str, dict[str, Any]]
    usage: _Usage


def most_tokens(title: str, text: str) -> int:
    """What one request can cost at most. In 1,320 requests no character took more than a token."""
    return min(QUESTION_TOKENS + len(title) + len(text[:TEXT_CHARACTERS]), MOST_TOKENS)


def _tokens(response: httpx2.Response, most: int) -> int:
    """What an answer that cannot be used cost: what it says itself, else the most."""
    try:
        return _Usage.model_validate(response.json()["usage"]).input_tokens
    except (ValueError, LookupError, TypeError):
        return most


def _read(response: httpx2.Response, lost: int, most: int) -> JevAnswer:
    """The answer, or JevError when it is not whole or comes from another model."""
    try:
        body = _Body.model_validate_json(response.content)
        yes = {topic.id: _Noul.model_validate(body.answers[topic.id]).noul for topic in TOPICS}
        main = _Choice.model_validate(body.answers[_MAIN])
        choices = {topic.id: main.probabilities[topic.en] for topic in TOPICS}
        choice = None if main.choice == _NONE else _ID_BY_NAME[main.choice]
    except (ValidationError, LookupError) as error:
        msg = f"Jev's answer is not what was asked for: {type(error).__name__}"
        raise JevError(msg, lost_tokens=lost + _tokens(response, most)) from None
    if body.model != MODEL:
        msg = f"the answer comes from another model than {MODEL}"
        raise JevStoppedError(msg, lost_tokens=lost + body.usage.input_tokens)
    return JevAnswer(Answer(yes, choice, choices), body.usage.input_tokens, lost)


def _wait(response: httpx2.Response | None, tries: int) -> float:
    """How long to wait: what the service asks, or twice as long each time."""
    try:
        asked = float(response.headers["retry-after"]) if response is not None else -1.0
    except (KeyError, ValueError):
        asked = -1.0
    # The comparison also refuses "nan", which no wait can take.
    seconds = asked if asked >= 0 else float(2**tries)
    return min(seconds, LONGEST_WAIT_SECONDS)


class JevClient:
    """One connection pool for many documents: `async with JevClient(key) as jev`."""

    def __init__(
        self,
        key: SecretStr,
        *,
        transport: httpx2.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        # A line break at the end of a stored key is no part of it.
        self._key = SecretStr(key.get_secret_value().strip())
        if len(self._key) >= SHORTEST:
            PortalKey.of("LAWC_TOPICS_JEV_API_KEY", self._key.get_secret_value()).hide_in_logs()
        self._sleep = sleep
        self._client = httpx2.AsyncClient(
            transport=transport, timeout=TIMEOUT_SECONDS, follow_redirects=False
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self._client.aclose()

    async def ask(self, title: str, text: str) -> JevAnswer:
        """What the document is about, from its title and the start of its text."""
        key = self._key.get_secret_value()
        if not (key.isascii() and key.isprintable()):
            msg = "the key holds a character that no request can carry"
            raise JevStoppedError(msg)
        with quiet_http():
            return await self._ask(key, title, text)

    async def _ask(self, key: str, title: str, text: str) -> JevAnswer:
        request = {
            "model": MODEL,
            "state": {"title": title, "text": text[:TEXT_CHARACTERS]},
            "questions": QUESTIONS,
        }
        said, lost, most = "", 0, most_tokens(title, text)
        for tries in range(TRIES):
            response: httpx2.Response | None = None
            try:
                async with asyncio.timeout(TIMEOUT_SECONDS):
                    response = await self._client.post(
                        URL,
                        headers={
                            "Authorization": f"Bearer {key}",
                            "User-Agent": "law-collector",
                        },
                        json=request,
                    )
            except (httpx2.HTTPError, TimeoutError, OSError) as error:
                said = type(error).__name__
                # Without a connection nothing was asked. After that the service may have answered,
                # and counted it, before the line broke.
                if not isinstance(error, _NOT_SENT):
                    lost += most
            else:
                status = response.status_code
                if response.is_success:
                    return _read(response, lost, most)
                said = f"HTTP {status}"
                if status in _STOP:
                    msg = f"Jev refused the key or the account: {said}"
                    raise JevStoppedError(msg, lost_tokens=lost)
                if status != 429 and status < 500:
                    msg = f"Jev refused the request: {said}"
                    kind = JevRefusedError if status in _REFUSED else JevError
                    raise kind(msg, lost_tokens=lost)
            if tries < TRIES - 1:
                await self._sleep(_wait(response, tries))
        msg = f"Jev gave no answer in {TRIES} tries: {said}"
        raise JevBusyError(msg, lost_tokens=lost)

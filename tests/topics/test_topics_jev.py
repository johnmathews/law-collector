"""Asking Jev: the request, what an answer must hold, and what happens without one."""

import io
import json
import logging
from collections.abc import Callable
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr

from lawc.logging import HIDDEN, configure_logging
from lawc.topics import jev
from lawc.topics.jev import (
    JevAnswer,
    JevBusyError,
    JevClient,
    JevError,
    JevStoppedError,
    most_tokens,
)
from lawc.topics.model import TOPIC_IDS, TOPICS
from lawc.topics.rule import topics_of

KEY = "ts_not_a_real_key"
TEXT = "A secret-looking text. " * 400
MOST = 4000 + len("A title") + 3500


def _body() -> dict[str, Any]:
    answers: dict[str, Any] = {topic: {"noul": 0.01} for topic in TOPIC_IDS}
    answers["transport"] = {"noul": 0.95}
    answers["main"] = {
        "choice": "Customs and trade",
        "confidence": 0.9,
        "probabilities": {t.en: 0.0 for t in TOPICS}
        | {"Customs and trade": 0.9, "None of these": 0.1},
    }
    return {"model": "jev-1.16.0", "answers": answers, "usage": {"input_tokens": 4116}}


class _Service:
    """Answers each request with the next of `answers`, and the last one from then on."""

    def __init__(self, *answers: httpx2.Response | Exception) -> None:
        self.answers = list(answers)
        self.requests: list[httpx2.Request] = []
        self.waits: list[float] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def _sleep(self, seconds: float) -> None:
        self.waits.append(seconds)

    async def ask(self, key: str = KEY) -> JevAnswer:
        transport = httpx2.MockTransport(self)
        async with JevClient(SecretStr(key), transport=transport, sleep=self._sleep) as client:
            return await client.ask("A title", TEXT)


async def test_the_request_holds_the_title_the_start_of_the_text_and_all_questions() -> None:
    service = _Service(httpx2.Response(200, json=_body()))
    await service.ask()
    (request,) = service.requests
    assert (request.method, str(request.url)) == ("POST", "https://api.typesafe.ai/v1/systemone")
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert request.headers["user-agent"] == "law-collector"
    sent = json.loads(request.content)
    assert sent["model"] == "jev-1.16.0"
    assert sent["state"] == {"title": "A title", "text": TEXT[:3500]}
    assert list(sent["questions"]) == [*TOPIC_IDS, "main"]


def test_the_questions_are_those_of_the_test() -> None:
    """A new value here means other questions, another model or another length of text.

    Jev passed its test with these, so a change needs the test again: docs/research/law-topics.md.
    """
    assert jev.QUESTIONS_VERSION == "0d8fedc0d742"


async def test_the_answer_becomes_topics() -> None:
    result = await _Service(httpx2.Response(200, json=_body())).ask()
    assert result.input_tokens == 4116
    assert result.answer.choice == "customs"
    assert topics_of(result.answer) == ("customs", "transport")


async def test_none_of_these_is_no_choice() -> None:
    body = _body()
    body["answers"]["main"]["choice"] = "None of these"
    assert (await _Service(httpx2.Response(200, json=body)).ask()).answer.choice is None


def _without_a_topic(body: dict[str, Any]) -> None:
    del body["answers"]["tax"]


def _without_a_choice_probability(body: dict[str, Any]) -> None:
    del body["answers"]["main"]["probabilities"]["Tax"]


def _with_an_unknown_choice(body: dict[str, Any]) -> None:
    body["answers"]["main"]["choice"] = "Astrology"


def _above_one(body: dict[str, Any]) -> None:
    body["answers"]["tax"]["noul"] = 1.2


@pytest.mark.parametrize(
    "broken",
    [
        _without_a_topic,
        _without_a_choice_probability,
        _with_an_unknown_choice,
        _above_one,
    ],
)
async def test_an_answer_that_is_not_whole_is_refused(
    broken: Callable[[dict[str, Any]], None],
) -> None:
    body = _body()
    broken(body)
    service = _Service(httpx2.Response(200, json=body))
    with pytest.raises(JevError) as raised:
        await service.ask()
    assert len(service.requests) == 1
    assert raised.value.lost_tokens == 4116


async def test_another_model_stops_at_once() -> None:
    service = _Service(httpx2.Response(200, json=_body() | {"model": "jev-1.17.0"}))
    with pytest.raises(JevStoppedError, match="another model") as raised:
        await service.ask()
    assert raised.value.lost_tokens == 4116


@pytest.mark.parametrize("text", ["<html>", "[]", '{"usage": {"input_tokens": -1}}'])
async def test_an_answer_that_does_not_say_its_cost_counts_as_the_dearest(text: str) -> None:
    with pytest.raises(JevError, match="not what was asked for") as raised:
        await _Service(httpx2.Response(200, text=text)).ask()
    assert raised.value.lost_tokens == MOST


async def test_a_line_that_breaks_after_the_question_counts_as_paid() -> None:
    broken = [httpx2.ReadTimeout("slow"), httpx2.ConnectError("no route")]
    result = await _Service(*broken, httpx2.Response(200, json=_body())).ask()
    assert (result.input_tokens, result.lost_tokens) == (4116, MOST)
    with pytest.raises(JevBusyError) as raised:
        await _Service(httpx2.ReadTimeout("slow")).ask()
    assert raised.value.lost_tokens == 6 * MOST


@pytest.mark.parametrize("status", [401, 402, 403])
async def test_a_refused_key_or_account_stops_at_once(status: int) -> None:
    service = _Service(httpx2.Response(status, text=f"bad key {KEY}"))
    with pytest.raises(JevStoppedError) as raised:
        await service.ask()
    assert len(service.requests) == 1
    assert KEY not in str(raised.value)


async def test_a_refused_request_is_not_sent_again() -> None:
    service = _Service(httpx2.Response(422, text=TEXT))
    with pytest.raises(JevError, match="HTTP 422") as raised:
        await service.ask()
    assert not isinstance(raised.value, JevBusyError | JevStoppedError)
    assert len(service.requests) == 1
    assert "secret-looking" not in str(raised.value)


async def test_a_busy_service_is_asked_again_after_the_wait_it_names() -> None:
    service = _Service(
        httpx2.Response(429, headers={"retry-after": "7"}),
        httpx2.Response(529),
        httpx2.Response(503, headers={"retry-after": "Sat, 02 Jan 2027 00:00:00 GMT"}),
        httpx2.Response(429, headers={"retry-after": "nan"}),
        httpx2.ConnectError("no route"),
        httpx2.Response(200, json=_body()),
    )
    assert (await service.ask()).answer.choice == "customs"
    assert service.waits == [7, 2, 4, 8, 16]


async def test_a_service_that_stays_busy_gives_up_after_six_tries() -> None:
    service = _Service(httpx2.Response(429, headers={"retry-after": "3600"}))
    with pytest.raises(JevBusyError, match="6 tries: HTTP 429"):
        await service.ask()
    assert len(service.requests) == 6
    assert service.waits == [60] * 5


def test_the_most_that_a_request_can_cost_is_above_all_that_were_measured() -> None:
    """The dearest of the 1,320 requests of the tests: 5,437 tokens for 3,636 characters."""
    assert 5437 <= most_tokens("x" * 136, TEXT) <= 8000
    assert most_tokens("x" * 100_000, TEXT) == 64_000


async def test_a_try_that_never_went_out_costs_nothing() -> None:
    for error in (httpx2.ConnectTimeout("slow"), httpx2.LocalProtocolError("bad header")):
        with pytest.raises(JevBusyError) as raised:
            await _Service(error).ask()
        assert raised.value.lost_tokens == 0


async def test_the_space_around_a_stored_key_is_no_part_of_it() -> None:
    service = _Service(httpx2.Response(200, json=_body()))
    await service.ask(f" {KEY}\n")
    assert service.requests[0].headers["authorization"] == f"Bearer {KEY}"


@pytest.mark.parametrize("key", ["ts_a\nb", "ts_é"])
async def test_a_key_that_no_request_can_carry_is_never_sent(key: str) -> None:
    service = _Service(httpx2.Response(200, json=_body()))
    with pytest.raises(JevStoppedError) as raised:
        await service.ask(key)
    assert service.requests == [] and key not in str(raised.value)


async def test_the_requests_leave_no_line_each_in_the_log(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO")
    await _Service(httpx2.Response(200, json=_body())).ask()
    assert [record for record in caplog.records if record.name == "httpx2"] == []


async def test_the_key_is_hidden_when_the_service_sends_it_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("lawc.logging._hidden", set())
    await _Service(httpx2.Response(200, json=_body())).ask()
    stream = io.StringIO()
    configure_logging("DEBUG", stream)
    logging.getLogger("httpcore2").debug("receive_response_headers x-echo=Bearer %s", KEY)
    assert HIDDEN in stream.getvalue() and KEY not in stream.getvalue()

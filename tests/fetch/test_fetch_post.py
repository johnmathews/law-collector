"""A POST that only reads (docs/fetch-layer.md §2.1): a GET in everything but its redirects,
its validators and the key of its stored state."""

import json
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import httpx2
import pytest

from lawc.blobstore import sha256_hex
from lawc.collectors.base import DocRef, FetchFailedError, NetworkDisabledError, SourceHttp
from lawc.fetch import FetchOutcome, FetchResult, HostPolicy, PriorSnapshot, request_key
from lawc.fetch.errors import HostClosedError
from lawc.fetch.request import json_body

if TYPE_CHECKING:
    from tests.fetch.conftest import Portals

HOST, OTHER = "api.example.test", "other.example.test"
URL = f"https://{HOST}/chapters"
BODY = {"to": "2027-01-01", "chapter": "COBS 2"}
MakePolicy = Callable[..., HostPolicy]


async def test_a_post_sends_its_body_as_json_and_stores_the_answer(
    portals: "Portals", policy: MakePolicy
) -> None:
    portals.answers = [
        httpx2.Response(200, content=b'{"a": 1}', headers={"content-type": "application/json"})
    ]
    async with portals.fetcher({HOST: policy()}) as fetcher:
        result = await fetcher.post_json(URL, BODY)
    [request] = portals.calls
    assert (request.method, str(request.url)) == ("POST", URL)
    assert request.headers["content-type"] == "application/json"
    assert request.headers["accept"] == "application/json"
    assert request.content == b'{"chapter":"COBS 2","to":"2027-01-01"}'
    assert (result.outcome, result.body, result.url) == (FetchOutcome.OK, b'{"a": 1}', URL)
    assert await portals.store.get(sha256_hex(b'{"a": 1}')) == b'{"a": 1}'
    counted = {"host": HOST, "status_class": "2xx"}
    assert portals.registry.get_sample_value("lawc_fetch_requests_total", counted) == 1
    outcome = {"host": HOST, "outcome": "ok"}
    assert portals.registry.get_sample_value("lawc_fetch_results_total", outcome) == 1


@pytest.mark.parametrize("first", [httpx2.Response(503), httpx2.ConnectError("gone")])
async def test_a_post_is_tried_again_with_the_same_body(
    portals: "Portals", policy: MakePolicy, first: httpx2.Response | Exception
) -> None:
    """These questions change nothing at the portal, so asking twice is safe."""
    portals.answers = [first, httpx2.Response(200, content=b"{}")]
    async with portals.fetcher({HOST: policy()}) as fetcher:
        result = await fetcher.post_json(URL, BODY)
    assert (result.outcome, result.attempts) == (FetchOutcome.OK, 2)
    assert [json.loads(request.content) for request in portals.calls] == [BODY, BODY]


async def test_posts_and_gets_share_one_pace(portals: "Portals") -> None:
    async with portals.fetcher({HOST: HostPolicy(accept="*/*", rate_per_second=0.5)}) as fetcher:
        await fetcher.fetch(URL)
        await fetcher.post_json(URL, BODY)
        await fetcher.post_json(URL, BODY)
    assert portals.clock.now == pytest.approx(4.0)


async def test_an_answer_to_a_post_is_judged_as_any_other(
    portals: "Portals", policy: MakePolicy
) -> None:
    portals.answers = [
        httpx2.Response(404),
        httpx2.Response(200, content=b"x" * 11),
        httpx2.Response(200, content=b"<html><form></form></html>"),
        httpx2.Response(403),
    ]
    async with portals.fetcher({HOST: policy(max_body_bytes=10)}) as fetcher:
        gone, large = [await fetcher.post_json(URL, BODY) for _ in range(2)]
        assert gone.outcome is FetchOutcome.NOT_FOUND
        assert (large.outcome, large.reason) == (
            FetchOutcome.ERROR,
            "response body exceeds the 10 bytes limit (it states 11)",
        )
        page = await fetcher.post_json(URL, BODY)
        assert page.outcome is FetchOutcome.ERROR
        refused = await fetcher.post_json(URL, BODY)
        assert refused.outcome is FetchOutcome.BLOCKED
        with pytest.raises(HostClosedError):
            await fetcher.post_json(URL, BODY)
    assert len(portals.calls) == 4


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@pytest.mark.parametrize("declared", [False, True])
@pytest.mark.parametrize("to", [f"https://{HOST}/v2/chapters", f"https://{OTHER}/login"])
async def test_a_redirect_of_a_post_is_a_failure_that_says_where_it_led(
    portals: "Portals", policy: MakePolicy, status: int, declared: bool, to: str
) -> None:
    portals.answers = [httpx2.Response(status, headers={"location": to})]
    statuses = [status] if declared else []
    hosts = {HOST: policy(accept_statuses=statuses), OTHER: policy()}
    async with portals.fetcher(hosts) as fetcher:
        result = await fetcher.post_json(URL, BODY)
    assert [str(request.url) for request in portals.calls] == [URL], "it was followed"
    assert (result.outcome, result.attempts, result.final_url) == (FetchOutcome.ERROR, 1, URL)
    # What happened, why it stops here, and what a person can do. No `;`: it ends a sentence.
    assert result.reason == (
        f"HTTP {status}: the portal sends this POST on to {to}, and a POST is not sent on. If "
        "the portal has moved, correct the address in source.toml"
    )
    assert portals.store.writes == 0


async def test_a_redirect_of_a_post_to_nowhere_has_a_reason_too(
    portals: "Portals", policy: MakePolicy
) -> None:
    portals.answers = [httpx2.Response(302)]
    async with portals.fetcher({HOST: policy()}) as fetcher:
        result = await fetcher.post_json(URL, BODY)
    assert (result.outcome, result.reason) == (
        FetchOutcome.ERROR,
        "HTTP 302 redirect without a Location header",
    )


async def test_a_body_that_is_no_json_is_the_callers_mistake(
    portals: "Portals", policy: MakePolicy
) -> None:
    async with portals.fetcher({HOST: policy()}) as fetcher:
        with pytest.raises(ValueError, match="JSON"):
            await fetcher.post_json(URL, {"n": float("nan")})
        with pytest.raises(ValueError, match="only http and https"):
            await fetcher.post_json("ftp://api.example.test/x", BODY)
    assert portals.calls == []


# --- the key of a request ------------------------------------------------------------- #


def test_the_key_of_a_get_is_its_address() -> None:
    assert request_key(URL) == URL


def test_the_key_of_a_post_is_its_address_and_its_body() -> None:
    key = request_key(URL, {"b": [1, {"d": 1, "c": 2}], "a": "é"})
    assert key == request_key(URL, {"a": "é", "b": [1, {"c": 2, "d": 1}]}), "the order of the keys"
    assert key != request_key(URL, {"a": "é", "b": [{"c": 2, "d": 1}, 1]}), "the order of a list"
    assert key != request_key(f"{URL}?x=1", {"b": [1, {"d": 1, "c": 2}], "a": "é"})
    assert request_key(URL, {}) != request_key(URL)
    digest = sha256_hex('{"a":"é","b":[1,{"c":2,"d":1}]}'.encode())
    assert key == f"POST {URL} sha256:{digest}"


def test_keys_that_are_numbers_sort_as_the_text_that_is_sent() -> None:
    """Whoever reads the sent body back gets texts, and has to find the same request."""
    body = {"part": {1: "a", 10: "b", 2: "c"}}
    read_back = json.loads(json_body(body))
    assert read_back == {"part": {"1": "a", "10": "b", "2": "c"}}
    assert request_key(URL, read_back) == request_key(URL, body)


async def test_the_key_of_a_post_is_no_address_that_can_be_asked(
    portals: "Portals", policy: MakePolicy
) -> None:
    """So a reader of `fetch_state` that takes it for one fails, and asks nothing."""
    async with portals.fetcher({HOST: policy()}) as fetcher:
        with pytest.raises(ValueError, match="http"):
            await fetcher.fetch(request_key(URL, BODY))
    assert portals.calls == []


async def test_a_result_carries_the_key_of_its_request(
    portals: "Portals", policy: MakePolicy
) -> None:
    async with portals.fetcher({HOST: policy()}) as fetcher:
        assert (await fetcher.fetch(URL)).request_key == URL
        assert (await fetcher.post_json(URL, BODY)).request_key == request_key(URL, BODY)


# --- what a collector sees ------------------------------------------------------------ #


class Remembering:
    """A store that has a prior snapshot for everything, and notes what it is told."""

    def __init__(self, sha256: str) -> None:
        self.sha256 = sha256
        self.asked: list[str] = []
        self.recorded: list[FetchResult] = []

    async def prior(self, url: str) -> PriorSnapshot | None:
        self.asked.append(url)
        return PriorSnapshot(sha256=self.sha256, etag='"v1"')

    async def record(self, result: FetchResult) -> None:
        self.recorded.append(result)


async def test_a_collectors_post_is_counted_recorded_and_never_conditional(
    portals: "Portals", policy: MakePolicy
) -> None:
    stored = await portals.store.put(b"{}")
    state = Remembering(stored.sha256)
    portals.answers = [httpx2.Response(200, content=b"{}"), httpx2.Response(403)]
    async with portals.fetcher({HOST: policy()}) as fetcher:
        http = SourceHttp(fetcher, portals.store, state)
        fetched = await http.post_json(URL, BODY)
        assert (fetched.ok, fetched.require_body()) == (True, b"{}")
        refused = await http.post_json(URL, BODY)
        with pytest.raises(FetchFailedError, match="403"):
            refused.require_body()
    assert portals.sent("if-none-match") == [None, None]
    assert state.asked == []
    assert [result.request_key for result in state.recorded] == [request_key(URL, BODY)] * 2
    assert (http.outcomes, http.outcomes_by_host[HOST]) == ({"ok": 1, "blocked": 1},) * 2
    assert http.refusal == "HTTP 403 Forbidden"


async def test_an_answer_becomes_a_snapshot_the_same_way_for_a_get_and_a_post(
    portals: "Portals", policy: MakePolicy
) -> None:
    headers = {"content-type": "application/json", "last-modified": "Fri, 01 Jan 2027 10:00:00 GMT"}
    portals.answers = [httpx2.Response(200, content=b'{"a": 1}', headers=headers)]
    ref = DocRef(native_id="COBS 2", url=URL)
    async with portals.fetcher({HOST: policy()}) as fetcher:
        http = SourceHttp(fetcher, portals.store)
        got = await http.snapshot(ref)
        posted = (await http.post_json(URL, BODY)).snapshot(ref)
        portals.answers = [httpx2.Response(404)]
        with pytest.raises(FetchFailedError, match="not_found"):
            (await http.post_json(URL, BODY)).snapshot(ref)

    def shown(raw: Any) -> dict[str, Any]:
        fields = {name: getattr(raw, name) for name in raw.__dataclass_fields__}
        del fields["retrieved_at"]
        return fields

    assert shown(posted) == shown(got)
    assert (posted.body, posted.source_url, posted.media_type) == (
        b'{"a": 1}',
        URL,
        "application/json",
    )


async def test_offline_a_post_is_refused_as_a_get_is() -> None:
    with pytest.raises(NetworkDisabledError, match="chapters"):
        await SourceHttp.offline().post_json(URL, BODY)

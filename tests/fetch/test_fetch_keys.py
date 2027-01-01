"""A portal's key (docs/fetch-layer.md §2.2): where it goes, and that nothing shows it.

Every key here is made up."""

import asyncio
import base64
import io
import json
import logging
import traceback
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

import httpx2
import pytest
from prometheus_client import CollectorRegistry, generate_latest
from pydantic import SecretStr, ValidationError

from lawc.blobstore import InMemoryBlobStore
from lawc.config import PORTAL_KEYS, Settings
from lawc.fetch import Fetcher, FetchMetrics, FetchOutcome, HostPolicy, RetryPolicy
from lawc.fetch.errors import HostClosedError, PortalKeyError
from lawc.fetch.keys import SHORTEST, PortalKey, key_end, portal_key
from lawc.logging import configure_logging

if TYPE_CHECKING:
    from tests.fetch.conftest import Portals

KEYED, OPEN = "api.example.test", "www.example.test"
URL = f"https://{KEYED}/chapters"
KEY = "MADE-UP-KEY.0123456789/abc+def=="
SETTING, VARIABLE = "uk_fca_handbook_api_key", "LAWC_UK_FCA_HANDBOOK_API_KEY"
REFUSED = f"HTTP 401: the key has expired or is refused ({VARIABLE})"
HIDDEN = "[key hidden]"
MakePolicy = Callable[..., HostPolicy]


def with_key(key: str) -> Settings:
    return Settings(_env_file=None, uk_fca_handbook_api_key=SecretStr(key))


@pytest.fixture
def hosts(policy: MakePolicy) -> dict[str, HostPolicy]:
    """One host that asks for a key, and one that does not."""
    return {KEYED: policy(bearer_setting=SETTING), OPEN: policy()}


# --- where the key goes ----------------------------------------------------------------- #


async def test_only_the_host_that_names_a_key_gets_it(
    portals: "Portals", hosts: dict[str, HostPolicy]
) -> None:
    async with portals.fetcher(hosts, with_key(KEY)) as fetcher:
        await fetcher.fetch(URL)
        await fetcher.post_json(URL, {})
        await fetcher.fetch(f"https://{OPEN}/x")
        await fetcher.post_json(f"https://{OPEN}/x", {})
    assert portals.sent("authorization") == [f"Bearer {KEY}", f"Bearer {KEY}", None, None]


@pytest.mark.parametrize(
    ("first", "then"),
    [
        (URL, [f"https://{OPEN}/x"]),
        (f"https://{OPEN}/x", [URL]),
        (URL, [f"https://{OPEN}/x", URL]),
        (URL, [f"{URL}/2"]),
    ],
)
async def test_after_a_redirect_the_key_goes_nowhere(
    portals: "Portals", hosts: dict[str, HostPolicy], first: str, then: list[str]
) -> None:
    """Not to another host, and not back to its own: the portal chose that address, not we."""
    portals.answers = [
        *(httpx2.Response(302, headers={"location": to}) for to in then),
        httpx2.Response(200, content=b"{}"),
    ]
    async with portals.fetcher(hosts, with_key(KEY)) as fetcher:
        result = await fetcher.fetch(first)
    assert (result.outcome, result.final_url) == (FetchOutcome.OK, then[-1])
    own = f"Bearer {KEY}" if first == URL else None
    assert portals.sent("authorization") == [own, *(None for _ in then)]


async def test_the_setting_is_the_only_way_to_send_a_key(
    portals: "Portals", hosts: dict[str, HostPolicy], policy: MakePolicy
) -> None:
    with pytest.raises(ValidationError, match="bearer_setting"):
        policy(default_headers={"authorization": "Bearer x"})
    async with portals.fetcher(hosts, with_key(KEY)) as fetcher:
        for url in (URL, f"https://{OPEN}/x"):
            with pytest.raises(ValueError, match="bearer_setting"):
                await fetcher.fetch(url, headers={"AUTHORIZATION": "Bearer x"})
        # httpx2 makes a header of these, in place of ours.
        for ask in (fetcher.fetch, lambda url: fetcher.post_json(url, {})):
            with pytest.raises(ValueError, match="user name or a password") as caught:
                await ask(f"https://someone:secret@{KEYED}/x")
            assert "secret" not in str(caught.value)
    assert portals.calls == []


async def test_the_key_never_goes_out_unencrypted(
    portals: "Portals", policy: MakePolicy, hosts: dict[str, HostPolicy]
) -> None:
    local = {"127.0.0.1": policy(bearer_setting=SETTING)}  # the server of a test
    async with portals.fetcher({**hosts, **local}, with_key(KEY)) as fetcher:
        with pytest.raises(ValueError, match="https"):
            await fetcher.fetch(f"http://{KEYED}/x")
        assert portals.calls == []
        assert (await fetcher.fetch(f"http://{OPEN}/x")).ok
        assert (await fetcher.fetch("http://127.0.0.1:1/x")).ok


# --- a key that cannot be used ------------------------------------------------------------ #


@pytest.mark.parametrize("around", ["\n", "\r\n", " ", "\t\n "])
async def test_spaces_and_line_ends_around_the_key_are_removed(
    portals: "Portals", hosts: dict[str, HostPolicy], around: str
) -> None:
    async with portals.fetcher(hosts, with_key(f"{around}{KEY}{around}")) as fetcher:
        assert (await fetcher.fetch(URL)).ok
    assert portals.sent("authorization") == [f"Bearer {KEY}"]


@pytest.mark.parametrize(
    "key",
    [
        "MADE-UP\nKEY-0123456789",
        "MADE-UP KEY-0123456789",
        "Bearer MADE-UP-KEY-0123456789",
        '"MADE-UP-KEY-0123456789"',
        "MADE-UP-KÉY-0123456789",
        "MADE-UP\x00KEY-0123456789",
        "MADE=UP-KEY-0123456789",
        "MADE-UP",
    ],
)
async def test_a_key_that_is_none_stops_before_any_request_and_is_not_shown(
    portals: "Portals", hosts: dict[str, HostPolicy], caplog: pytest.LogCaptureFixture, key: str
) -> None:
    caplog.set_level(logging.DEBUG)
    with pytest.raises(PortalKeyError) as caught:
        portals.fetcher(hosts, with_key(key))
    assert portals.calls == []
    said = str(caught.value)
    assert said.startswith(f"no request went to {KEYED}: the text in {VARIABLE} is no key")
    everything = "".join(traceback.format_exception(caught.value)) + caplog.text + repr(caught)
    for part in ("MADE", "KEY-0", "0123", "UP"):
        assert part not in everything
    assert (caught.value.__cause__, caught.value.host) == (None, KEYED)


@pytest.mark.parametrize("key", ["", " \n"])
async def test_a_missing_key_stops_before_any_request_and_says_what_to_do(
    portals: "Portals", hosts: dict[str, HostPolicy], key: str
) -> None:
    with pytest.raises(PortalKeyError) as caught:
        portals.fetcher(hosts, with_key(key))
    assert str(caught.value) == (
        f"no request went to {KEYED}: its key is missing. Set {VARIABLE} and recreate the worker"
    )
    assert portals.calls == []


async def test_a_key_goes_to_no_other_host_than_its_own_whatever_the_policy_says(
    portals: "Portals", policy: MakePolicy
) -> None:
    """`source.toml` is data that a repair can change. Which portal gets a key is in the code."""
    elsewhere = {"collect.example.org": policy(bearer_setting=SETTING)}
    with pytest.raises(PortalKeyError) as caught:
        portals.fetcher(elsewhere, with_key(KEY))
    assert str(caught.value) == (
        f"no request went to collect.example.org: {VARIABLE} holds the key of another portal. If "
        "the portal has moved, a person adds its new address to PORTAL_KEYS in lawc/config.py"
    )
    assert portals.calls == []


async def test_a_fetcher_without_such_a_host_needs_no_key(
    portals: "Portals", policy: MakePolicy
) -> None:
    async with portals.fetcher({OPEN: policy()}, with_key("")) as fetcher:
        assert (await fetcher.fetch(f"https://{OPEN}/x")).ok


def test_a_policy_names_only_a_setting_for_a_portals_key(policy: MakePolicy) -> None:
    assert policy(bearer_setting=SETTING).bearer_setting == SETTING
    for name in PORTAL_KEYS:
        field = Settings.model_fields[name]
        assert (field.annotation, field.default) == (SecretStr, SecretStr(""))
    # Other secrets are none of a portal's business, and a pasted key must not be repeated.
    for name in ("s3_secret_access_key", "digest_resend_api_key", "metrics_port", KEY, ""):
        with pytest.raises(ValidationError, match=SETTING) as caught:
            policy(bearer_setting=name)
        assert not name or name not in str(caught.value)


# --- a refused key ------------------------------------------------------------------------ #


async def test_a_401_to_the_key_says_so_and_closes_the_host(
    portals: "Portals", hosts: dict[str, HostPolicy]
) -> None:
    portals.answers = [httpx2.Response(401, content=b"Unauthorized")]
    async with portals.fetcher(hosts, with_key(KEY)) as fetcher:
        result = await fetcher.post_json(URL, {})
        assert (result.outcome, result.reason) == (FetchOutcome.BLOCKED, REFUSED)
        with pytest.raises(HostClosedError, match="the key has expired or is refused"):
            await fetcher.fetch(URL)
    assert len(portals.calls) == 1


async def test_a_401_to_a_request_without_the_key_keeps_its_reason(
    portals: "Portals", hosts: dict[str, HostPolicy]
) -> None:
    portals.answers = [httpx2.Response(401)]
    ordinary = "HTTP 401: the portal asks for a login"
    async with portals.fetcher(hosts, with_key(KEY)) as fetcher:
        assert (await fetcher.fetch(f"https://{OPEN}/x")).reason == ordinary
    portals.answers = [httpx2.Response(302, headers={"location": URL}), httpx2.Response(401)]
    async with portals.fetcher(hosts, with_key(KEY)) as fetcher:
        assert (await fetcher.fetch(f"https://{OPEN}/x")).reason == ordinary


async def test_a_bot_check_with_a_401_stays_a_bot_check(
    portals: "Portals", hosts: dict[str, HostPolicy]
) -> None:
    portals.answers = [httpx2.Response(401, headers={"cf-mitigated": "challenge"})]
    async with portals.fetcher(hosts, with_key(KEY)) as fetcher:
        assert "Cloudflare challenge" in (await fetcher.fetch(URL)).reason


# --- a portal that sends the key back ------------------------------------------------------ #


def holds_the_key(*texts: object) -> bool:
    """Whether a part of it that says something is in one of them."""
    shown = "".join(t.decode("latin-1") if isinstance(t, bytes) else str(t) for t in texts)
    return any(part in shown for part in (KEY, quote(KEY, safe=""), "MADE-UP", "9012345"))


@pytest.mark.parametrize("status", [400, 401, 404, 500])
async def test_an_error_page_with_the_key_in_it_does_not_bring_it_in(
    portals: "Portals", hosts: dict[str, HostPolicy], caplog: pytest.LogCaptureFixture, status: int
) -> None:
    caplog.set_level(logging.DEBUG)
    headers = {"x-you-sent": f"Bearer {KEY}", "etag": f'"{KEY}"', "x-other": "kept"}
    portals.answers = [
        httpx2.Response(status, headers=headers, content=f"bad token {KEY}!".encode())
    ]
    async with portals.fetcher(hosts, with_key(KEY)) as fetcher:
        result = await fetcher.fetch(URL)
    assert not result.ok
    assert result.body == f"bad token {HIDDEN}!".encode()
    assert result.headers["x-you-sent"] == f"Bearer {HIDDEN}"
    assert result.headers["x-other"] == "kept"
    seen = (result, result.headers, result.body, generate_latest(portals.registry), caplog.text)
    assert not holds_the_key(*seen)


async def test_a_page_whose_title_cuts_the_key_off_shows_no_part_of_it(
    portals: "Portals", policy: MakePolicy
) -> None:
    """A title goes into the reason, cut at 80 characters: so the key goes first."""
    long = "MADE-UP-KEY." + "0123456789" * 20
    page = f"<html><title>Refused: {long}</title></html>".encode()
    portals.answers = [httpx2.Response(200, content=page)]
    async with portals.fetcher({KEYED: policy(bearer_setting=SETTING)}, with_key(long)) as fetcher:
        result = await fetcher.fetch(URL)
    assert "web page" in result.reason
    assert HIDDEN in result.reason
    assert not holds_the_key(result.reason, result.body)


async def test_a_waf_header_or_a_cut_answer_with_the_key_shows_none(
    portals: "Portals", hosts: dict[str, HostPolicy]
) -> None:
    portals.answers = [httpx2.Response(200, headers={"x-partial": KEY}, content=b"{}")]
    async with portals.fetcher(hosts, with_key(KEY)) as fetcher:
        result = await fetcher.fetch(URL, incomplete_if=["x-partial"])
        assert "marked incomplete" in result.reason
        portals.answers = [httpx2.Response(202, headers={"x-amzn-waf-action": KEY})]
        blocked = await fetcher.fetch(URL)
    assert blocked.outcome is FetchOutcome.BLOCKED
    assert not holds_the_key(result.reason, blocked.reason)


async def test_a_good_answer_with_the_key_in_it_is_not_stored(
    portals: "Portals", hosts: dict[str, HostPolicy]
) -> None:
    portals.answers = [httpx2.Response(200, content=json.dumps({"token": KEY}).encode())]
    async with portals.fetcher(hosts, with_key(KEY)) as fetcher:
        result = await fetcher.fetch(URL)
    assert (result.outcome, result.attempts, result.reason) == (
        FetchOutcome.ERROR,
        1,
        "HTTP 200: the answer holds our key, so it is not stored",
    )
    assert portals.store.writes == 0
    assert not holds_the_key(result, result.body)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16", "utf-16-le", "utf-16-be"])
@pytest.mark.parametrize(
    "written",
    [
        KEY,
        quote(KEY, safe=""),
        KEY.replace("/", "\\/"),
        KEY.replace("+", "\\u002b").replace("=", "\\u003D").replace("/", "\\u002F"),
    ],
)
async def test_the_key_is_found_however_an_answer_writes_it(
    portals: "Portals", hosts: dict[str, HostPolicy], encoding: str, written: str
) -> None:
    """As JSON may escape it, and in UTF-16, which the classification reads too."""
    page = f'{{"token": "{written}", "kept": 1}}'.encode(encoding)
    title = f"<html><title>Refused: {written}</title></html>".encode(encoding)
    kind = {"content-type": f"text/html; charset={encoding}"}
    portals.answers = [
        httpx2.Response(200, content=page),
        httpx2.Response(200, content=title, headers=kind),
    ]
    async with portals.fetcher(hosts, with_key(KEY)) as fetcher:
        good, web = await fetcher.fetch(URL), await fetcher.fetch(URL)
    assert good.reason == "HTTP 200: the answer holds our key, so it is not stored"
    assert portals.store.writes == 0
    assert "web page" in web.reason
    for result in (good, web):
        assert result.body is not None
        body = result.body.decode(encoding)
        assert HIDDEN in body
        assert not holds_the_key(result.reason, body)


async def test_a_cookie_with_the_key_in_it_goes_to_no_other_host(
    portals: "Portals", policy: MakePolicy
) -> None:
    hosts = {KEYED: policy(bearer_setting=SETTING), OPEN: policy()}
    for value, kept in ((KEY, None), ("ordinary", "session=ordinary")):
        cookie = f"session={value}; Domain=example.test; Path=/"
        portals.calls.clear()
        portals.answers = [httpx2.Response(200, headers={"set-cookie": cookie}, content=b"{}")]
        async with portals.fetcher(hosts, with_key(KEY)) as fetcher:
            await fetcher.fetch(URL)
            await fetcher.fetch(f"https://{OPEN}/x")
        assert portals.sent("cookie") == [None, kept]


@pytest.mark.parametrize("shown", [KEY, quote(KEY, safe="")])
@pytest.mark.parametrize("to", [OPEN, KEYED, "elsewhere.example.test"])
async def test_a_redirect_to_an_address_with_the_key_in_it_is_not_followed(
    portals: "Portals", hosts: dict[str, HostPolicy], shown: str, to: str
) -> None:
    portals.answers = [httpx2.Response(302, headers={"location": f"https://{to}/in?key={shown}"})]
    async with portals.fetcher(hosts, with_key(KEY)) as fetcher:
        result = await fetcher.fetch(URL)
        posted = await fetcher.post_json(URL, {})
    assert len(portals.calls) == 2
    assert result.outcome is posted.outcome is FetchOutcome.ERROR
    assert result.reason == "HTTP 302: redirect to an address with our key in it, not followed"
    assert not holds_the_key(result, result.headers, posted, posted.headers)


async def test_an_error_of_the_connection_shows_no_key(
    portals: "Portals", policy: MakePolicy
) -> None:
    portals.answers = [httpx2.ConnectError(f"could not send b'Bearer {KEY}'")]
    once = policy(bearer_setting=SETTING, retry=RetryPolicy(max_attempts=1))
    async with portals.fetcher({KEYED: once}, with_key(KEY)) as fetcher:
        result = await fetcher.fetch(URL)
    assert result.reason == f"ConnectError: could not send b'Bearer {HIDDEN}'"


@pytest.mark.parametrize(
    ("status", "start"), [(200, ""), (429, "HTTP 429 broke off in its body: ")]
)
async def test_an_answer_that_breaks_off_shows_no_key(
    portals: "Portals", policy: MakePolicy, status: int, start: str
) -> None:
    """The library's error can quote what it read. A 429 is kept, as it asks for less."""

    async def broken() -> AsyncIterator[bytes]:
        yield b"{"
        raise httpx2.ReadError(f"peer closed after b'Bearer {KEY}'")

    portals.answers = [httpx2.Response(status, content=broken())]
    retry = RetryPolicy(max_attempts=1)
    once = policy(bearer_setting=SETTING, retry=retry, accept_statuses=[429])
    async with portals.fetcher({KEYED: once}, with_key(KEY)) as fetcher:
        result = await fetcher.fetch(URL)
    assert result.reason == f"{start}ReadError: peer closed after b'Bearer {HIDDEN}'"


def test_nothing_about_the_key_prints_it(portals: "Portals", hosts: dict[str, HostPolicy]) -> None:
    settings = with_key(KEY)
    key = portal_key(KEYED, SETTING, settings)
    fetcher = portals.fetcher(hosts, settings)
    assert not holds_the_key(repr(key), str(key), repr(settings), repr(fetcher), vars(fetcher))


# --- the log ------------------------------------------------------------------------------- #


async def _served(answer: bytes, policies: dict[str, HostPolicy], settings: Settings) -> Any:
    """What a Fetcher says of an answer that came over a real connection on this machine."""

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readuntil(b"\r\n\r\n")
        writer.write(answer)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    metrics = FetchMetrics(CollectorRegistry())
    async with (
        server,
        Fetcher(policies, InMemoryBlobStore(), metrics=metrics, settings=settings) as fetcher,
    ):
        return await fetcher.fetch(f"http://127.0.0.1:{port}/x")


@pytest.mark.parametrize("key", [KEY, f"{KEY}\n"])
async def test_a_key_with_a_line_end_shows_in_no_reason_and_no_log(
    policy: MakePolicy, caplog: pytest.LogCaptureFixture, key: str
) -> None:
    """Finding F3: httpx2's error for an illegal header value quotes it, at DEBUG and in
    the reason, and from there it went into the run's stats and the daily email."""
    caplog.set_level(logging.DEBUG)
    policies = {"127.0.0.1": policy(bearer_setting=SETTING, retry=RetryPolicy(max_attempts=1))}
    result = await _served(b"HTTP/1.1 500 no\r\ncontent-length: 0\r\n\r\n", policies, with_key(key))
    assert result.reason == "HTTP 500 is not a success status for this host"
    assert "send_request_headers" in caplog.text, "the client's own DEBUG lines are in the log"
    assert not holds_the_key(result, result.headers, caplog.text)


async def test_the_log_hides_a_key_that_the_portal_sends_back(policy: MakePolicy) -> None:
    """httpcore2 writes every header of an answer at DEBUG, before this code sees it."""
    stream = io.StringIO()
    configure_logging("DEBUG", stream)
    policies = {"127.0.0.1": policy(bearer_setting=SETTING)}
    answer = f"HTTP/1.1 404 no\r\nX-Sent: {KEY}\r\ncontent-length: 0\r\n\r\n".encode()
    await _served(answer, policies, with_key(KEY))
    log = stream.getvalue()
    assert "receive_response_headers.complete" in log
    assert f"(b'X-Sent', b'{HIDDEN}')" in log
    assert not holds_the_key(log)
    try:
        raise RuntimeError(f"someone wrote {KEY}")
    except RuntimeError:
        logging.getLogger("x").exception("oops", extra={"url": quote(KEY, safe="")})
    lines = [json.loads(line) for line in stream.getvalue().splitlines()]
    assert HIDDEN in lines[-1]["exc_info"]
    assert lines[-1]["url"] == HIDDEN
    assert not holds_the_key(stream.getvalue())


def test_a_key_that_starts_like_another_is_hidden_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    """The log hides the longest first. Else a shorter key leaves the end of a longer one."""
    monkeypatch.setattr("lawc.logging._hidden", set())
    for length in range(SHORTEST, len(KEY) + 1):
        PortalKey.of(VARIABLE, KEY[:length]).hide_in_logs()
    stream = io.StringIO()
    configure_logging("INFO", stream)
    logging.getLogger("x").info("sent %s.", KEY)
    assert json.loads(stream.getvalue())["msg"] == f"sent {HIDDEN}."


# --- when the key ends ---------------------------------------------------------------------- #


def jwt(claims: object) -> str:
    """An unsigned token that a portal could give."""
    parts = [json.dumps({"alg": "HS256"}).encode(), json.dumps(claims).encode(), b"no signature"]
    return ".".join(base64.urlsafe_b64encode(part).decode().rstrip("=") for part in parts)


def test_the_end_of_a_key_is_read_from_the_key_itself() -> None:
    ends = datetime(2027, 1, 14, 12, 0, tzinfo=UTC)
    assert key_end(jwt({"sub": "x", "exp": int(ends.timestamp())})) == ends
    assert key_end(jwt({"exp": ends.timestamp() + 0.5})) is not None
    key = portal_key(KEYED, SETTING, with_key(jwt({"exp": int(ends.timestamp())})))
    assert key.ends == ends


@pytest.mark.parametrize(
    "token",
    [
        "",
        KEY,
        "a.b.c",
        "..",
        "é.é.é",
        "a.b",
        jwt({}),
        jwt([1]),
        jwt("text"),
        jwt(None),
        jwt({"exp": "soon"}),
        jwt({"exp": True}),
        jwt({"exp": None}),
        jwt({"exp": 10**30}),
        jwt({"exp": -(10**30)}),
        jwt({"exp": float("nan")}),
        jwt({"exp": float("inf")}),
        jwt({"exp": 253402300799}),  # the last second that UTC knows, a day too far elsewhere
        "x." + base64.urlsafe_b64encode(b"[" * 200_000).decode() + ".x",
        "x." + base64.urlsafe_b64encode(b"\xff\xfe{").decode() + ".x",
    ],
)
def test_a_strange_token_has_no_end_and_raises_nothing(token: str) -> None:
    assert key_end(token) is None

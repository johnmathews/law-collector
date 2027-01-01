"""law-collector's egress proxy for the repair agent: the only holder of the API key.

One proxy runs per agent session (docs/repair-agent.md §4, ADR-0015). It listens on a unix
socket that only the session's runner can reach, and it:

- forwards only `POST /v1/messages` and `POST /v1/messages/count_tokens` to one fixed
  destination, `https://api.anthropic.com`, checking its certificate. Nothing in a request
  can change the destination. `CONNECT`, absolute URLs, any other `Host`, path or method
  are refused.
- refuses a request head with a control character (CR, LF, NUL, ...) anywhere in it, a
  header name that is not an HTTP token, or a repeated header that must be single, so no
  request can carry a second, smuggled one to Anthropic.
- forwards only an allowlist of the client's headers (`anthropic-version`, listed
  `anthropic-beta` values, `accept`, `user-agent`, `x-stainless-*`); the rest are dropped,
  the client's credentials included, and the proxy adds the key, read from a file at start.
- reads each request body and refuses any top-level field it does not list, server-side
  tools (web search and fetch run on Anthropic's servers and could reach any URL), URL and
  file sources, PDFs, and any model but its own.
- meters each response's token usage, prices it, and refuses a request whose worst case
  would take the session past its cap. The worst case counts every byte of the body as a
  token written to the cache, plus `max_tokens` of output, so the cap holds.
- logs every request, refused, admitted or forwarded, as JSON on stdout. Every line carries
  `committed_usd`: the spend so far plus the worst case of every request in flight. A
  request is logged as admitted before a byte of it goes upstream.
- ends at SIGTERM with one last line, `stopped`: its total, with the worst case of what was
  still in flight, and the calls and tokens. The agent gate counts the money by that line
  only. A log that ends otherwise has lost lines, and then the whole cap counts.

Standard library only, so there is no dependency to audit or keep up to date.
"""

import argparse
import asyncio
import contextlib
import json
import os
import re
import signal
import ssl
import string
import sys
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

UPSTREAM_HOST = "api.anthropic.com"
UPSTREAM_PORT = 443
ALLOWED_HOST_HEADERS = frozenset({UPSTREAM_HOST, "127.0.0.1", "localhost"})
PATHS = frozenset({"/v1/messages", "/v1/messages/count_tokens"})
ALLOWED_QUERIES = frozenset({"", "beta=true"})
MAX_HEADER_BYTES = 64 * 1024
MAX_HEADERS = 100
MAX_BODY = 32 * 1024 * 1024
MAX_IN_FLIGHT = 4
MAX_OUTPUT_TOKENS = 128_000
MAX_DEPTH = 64
# Worst-case input tokens: one per body byte, plus these (an image can cost more tokens
# than its bytes; the API adds a little to every request).
IMAGE_TOKENS = 5_000
OVERHEAD_TOKENS = 4_096
UPSTREAM_TIMEOUT = 300.0
MILLION = Decimal(1_000_000)


@dataclass(frozen=True)
class Price:
    """US dollars per million tokens."""

    input: Decimal
    output: Decimal
    cache_read: Decimal


# Anthropic's prices as of 2026-11-03. Claude Haiku 5.5 at its price above 100K tokens of
# prompt, the higher of its two. A model not listed here is refused.
PRICES: dict[str, Price] = {
    "claude-opus-5-5": Price(Decimal("4"), Decimal("20"), Decimal("0.20")),
    "claude-sonnet-5-5": Price(Decimal("2"), Decimal("10"), Decimal("0.10")),
    "claude-haiku-5-5": Price(Decimal("0.50"), Decimal("2.50"), Decimal("0.05")),
}
# What the last line says of the calls to the model: our name for it, and Anthropic's.
TOKENS = {
    "input_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "cache_read_tokens": "cache_read_input_tokens",
    "cache_write_tokens": "cache_creation_input_tokens",
}
CACHE_WRITE_5M = Decimal("1.25")
CACHE_WRITE_1H = Decimal(2)

# The request head (docs/repair-agent.md §4). An HTTP token (RFC 9110) for methods and
# header names; header values of visible ASCII, space and tab only: no CR, LF, NUL or
# other control character, and no byte above 0x7e, which no forwarded header needs.
TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
FIELD_VALUE = re.compile(r"[\t\x20-\x7e]*")
REQUEST_LINE = re.compile(r"([!#$%&'*+.^_`|~0-9A-Za-z-]+) ([\x21-\x7e]+) (HTTP/1\.[01])")
# Headers a request may carry once at most: a repeat is how requests get smuggled.
SINGLE_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "x-api-key",
        "authorization",
        "content-type",
        "anthropic-version",
        "anthropic-beta",
        "accept",
        "user-agent",
    }
)
# The client headers that go upstream; every other is dropped. The proxy itself sets host,
# x-api-key, content-type, content-length, accept-encoding and connection. Claude Code also
# sends x-app, x-claude-code-session-id and anthropic-dangerous-direct-browser-access, which
# the API does not need.
FORWARDED_HEADERS = ("anthropic-version", "anthropic-beta", "accept", "user-agent")
STAINLESS_PREFIX = "x-stainless-"  # the Anthropic SDK's client details
MAX_STAINLESS_HEADERS = 16
MAX_STAINLESS_VALUE = 256
MAX_FORWARDED_VALUE = 512
API_VERSION = re.compile(r"\d{4}-\d{2}-\d{2}")
# The betas Claude Code 2.1.346 (Agent SDK 0.2.193) sends, for every priced model, captured
# by the sandbox tests' stub model server. Any other is refused, so an SDK upgrade that
# adds one fails the end-to-end test instead of passing unreviewed.
ALLOWED_BETAS = frozenset(
    {
        "claude-code-20250219",
        "interleaved-thinking-2025-05-14",
        "context-management-2025-06-27",
        "per-turn-control-2026-07-01",
        "mid-conversation-tool-changes-2026-07-01",
        "thinking-token-count-2026-05-13",
        "effort-2025-11-24",
        "thinking-display-updates-2026-08-18",
    }
)
DROP_RESPONSE_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-connection",
        "transfer-encoding",
        "content-length",
        "trailer",
        "upgrade",
        "set-cookie",
    }
)
# The top-level request fields that may go upstream: what Claude Code sends (captured by
# the stub model server), plus tool_choice, stop_sequences and top-level cache_control.
# Anything else is refused: mcp_servers, container, fallbacks, speed, service_tier, ...
ALLOWED_FIELDS = frozenset(
    {
        "context_management",
        "max_tokens",
        "messages",
        "metadata",
        "model",
        "output_config",
        "stream",
        "system",
        "thinking",
        "tools",
        "tool_choice",
        "stop_sequences",
        "cache_control",
    }
)
# Content blocks that only server-side tools produce or consume.
REFUSED_BLOCKS = frozenset(
    {
        "server_tool_use",
        "mcp_tool_use",
        "mcp_tool_result",
        "container_upload",
        "web_search_tool_result",
        "web_fetch_tool_result",
        "code_execution_tool_result",
        "bash_code_execution_tool_result",
        "text_editor_code_execution_tool_result",
        "tool_search_tool_result",
    }
)
ALLOWED_SOURCES = frozenset({"base64", "text", "content"})
TOKEN_CHARS = frozenset(string.ascii_letters + string.digits + "-_.")


class Refused(Exception):  # noqa: N818 - a response, not a failure
    """A request the proxy answers itself, without forwarding it."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status
        self.reason = reason


@dataclass
class Request:
    method: str
    target: str
    headers: list[tuple[str, str]]
    body: bytes = b""

    def header(self, name: str) -> list[str]:
        return [value for key, value in self.headers if key == name]


@dataclass
class Meter:
    """Reads a response's token usage as it streams past."""

    streaming: bool
    usage: dict[str, Any] = field(default_factory=dict)
    final: bool = False
    _buffer: bytes = b""
    _size: int = 0

    def feed(self, data: bytes) -> None:
        self._size += len(data)
        if self._size > MAX_BODY:
            return
        self._buffer += data
        if not self.streaming:
            return
        *lines, self._buffer = self._buffer.split(b"\n")
        for line in lines:
            self._line(line.strip())

    def finish(self) -> None:
        if self.streaming:
            self._line(self._buffer.strip())
            return
        with contextlib.suppress(ValueError, UnicodeDecodeError):
            body = json.loads(self._buffer)
            if isinstance(body, dict) and isinstance(body.get("usage"), dict):
                self._merge(body["usage"])
                self.final = True

    def _line(self, line: bytes) -> None:
        if not line.startswith(b"data:"):
            return
        try:
            event = json.loads(line[5:])
        except (ValueError, UnicodeDecodeError):
            return
        if not isinstance(event, dict):
            return
        if event.get("type") == "message_start" and isinstance(event.get("message"), dict):
            usage = event["message"].get("usage")
            if isinstance(usage, dict):
                self._merge(usage)
        elif event.get("type") == "message_delta" and isinstance(event.get("usage"), dict):
            self._merge(event["usage"])
            self.final = True

    def _merge(self, usage: dict[str, Any], into: dict[str, Any] | None = None) -> None:
        target = self.usage if into is None else into
        for key, value in usage.items():
            if isinstance(value, bool):
                continue
            if isinstance(value, int) and value >= 0:
                target[key] = max(int(target.get(key, 0)), value)
            elif isinstance(value, dict):
                nested = target.setdefault(key, {})
                if isinstance(nested, dict):
                    self._merge(value, nested)

    def cost(self, price: Price) -> Decimal:
        usage = self.usage

        def tokens(key: str, source: dict[str, Any] = usage) -> Decimal:
            value = source.get(key, 0)
            return Decimal(value) if isinstance(value, int) else Decimal(0)

        written = tokens("cache_creation_input_tokens")
        breakdown = usage.get("cache_creation")
        if isinstance(breakdown, dict) and breakdown:
            short = tokens("ephemeral_5m_input_tokens", breakdown)
            long = tokens("ephemeral_1h_input_tokens", breakdown)
            rest = max(written - short - long, Decimal(0))
            write_cost = short * CACHE_WRITE_5M + (long + rest) * CACHE_WRITE_1H
        else:
            write_cost = written * CACHE_WRITE_1H
        total = (
            tokens("input_tokens") * price.input
            + write_cost * price.input
            + tokens("cache_read_input_tokens") * price.cache_read
            + tokens("output_tokens") * price.output
        )
        return total / MILLION


def _blocks(content: Any, depth: int = 0) -> Iterator[dict[str, Any]]:
    """Every content block in a message's or the system prompt's content, nested included.

    Only content blocks are inspected: a tool's input schema or a tool call's arguments
    are the model's own data, and may name fields `type`, `source` or `file_id` freely.
    """
    if depth > MAX_DEPTH:
        raise Refused(400, "the request body is nested too deeply")
    if isinstance(content, str) or content is None:
        return
    if not isinstance(content, list):
        raise Refused(400, "content must be a string or a list of blocks")
    for block in content:
        if not isinstance(block, dict) or not isinstance(block.get("type"), str):
            raise Refused(400, "each content block must be an object with a type")
        yield block
        if block["type"] in {"tool_result", "search_result"}:
            yield from _blocks(block.get("content"), depth + 1)
        source = block.get("source")
        if isinstance(source, dict) and source.get("type") == "content":
            yield from _blocks(source.get("content"), depth + 1)


def _write_rate(node: Any, rate: Decimal) -> Decimal:
    cache = node.get("cache_control") if isinstance(node, dict) else None
    if isinstance(cache, dict):
        return max(rate, CACHE_WRITE_1H if cache.get("ttl") == "1h" else CACHE_WRITE_5M)
    return rate


@dataclass(frozen=True)
class Checked:
    """A request body that passed the checks, and what its worst case costs."""

    model: str
    worst_usd: Decimal


def check_body(path: str, body: dict[str, Any], *, model: str, size: int) -> Checked:
    """Refuse anything that reaches beyond the conversation; price the worst case."""
    if body.get("model") != model:
        raise Refused(403, f"only the model {model} may be used in this session")
    price = PRICES[model]
    for name in body:
        if name not in ALLOWED_FIELDS:
            raise Refused(403, f"the request field {name[:60]!r} is not allowed through this proxy")
    write_rate = _write_rate(body, Decimal(1))
    tools = body.get("tools", [])
    if not isinstance(tools, list):
        raise Refused(400, "tools must be a list")
    for tool in tools:
        if not isinstance(tool, dict):
            raise Refused(400, "each tool must be an object")
        kind = tool.get("type", "custom")
        if kind != "custom":
            raise Refused(403, f"server-side tools are refused (tool type {str(kind)[:60]!r})")
        write_rate = _write_rate(tool, write_rate)
    messages = body.get("messages", [])
    if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
        raise Refused(400, "messages must be a list of objects")
    contents = [body.get("system"), *(message.get("content") for message in messages)]
    images = 0
    for content in contents:
        for block in _blocks(content):
            kind = block["type"]
            if kind in REFUSED_BLOCKS:
                raise Refused(403, f"content blocks of type {kind!r} are refused")
            source = block.get("source")
            if "file_id" in block or (isinstance(source, dict) and "file_id" in source):
                raise Refused(403, "references to uploaded files are refused")
            if isinstance(source, dict):
                source_type = source.get("type")
                if source_type not in ALLOWED_SOURCES:
                    raise Refused(403, f"{str(source_type)[:40]!r} sources are refused")
                if source.get("media_type") == "application/pdf":
                    raise Refused(403, "PDF documents are refused")
            if kind == "image":
                images += 1
            write_rate = _write_rate(block, write_rate)
    if path == "/v1/messages/count_tokens":
        return Checked(model, Decimal(0))
    max_tokens = body.get("max_tokens")
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int):
        raise Refused(400, "max_tokens must be an integer")
    if not 0 < max_tokens <= MAX_OUTPUT_TOKENS:
        raise Refused(403, f"max_tokens must be between 1 and {MAX_OUTPUT_TOKENS}")
    input_tokens = Decimal(size + IMAGE_TOKENS * images + OVERHEAD_TOKENS)
    worst = (input_tokens * price.input * write_rate + Decimal(max_tokens) * price.output) / MILLION
    return Checked(model, worst)


def log(event: str, **fields: Any) -> None:
    print(json.dumps({"event": event, **fields}, default=str), flush=True)


async def read_request(reader: asyncio.StreamReader) -> Request:
    """Read one HTTP/1.1 request's head. Raises Refused for anything malformed.

    Lines end at CRLF only, and a bare CR or LF (or any other control character) inside a
    line is refused, not passed on: forwarded, it could end a header, or the whole head,
    early on the upstream connection and start a second request there.
    """
    try:
        line = await reader.readuntil(b"\r\n")
    except asyncio.LimitOverrunError as error:
        raise Refused(431, "the request line is too long") from error
    total = len(line)
    match = REQUEST_LINE.fullmatch(line[:-2].decode("latin-1"))
    if match is None:
        raise Refused(400, "malformed request line, or not HTTP/1.x")
    method, target, _ = match.groups()
    headers: list[tuple[str, str]] = []
    while True:
        try:
            raw = await reader.readuntil(b"\r\n")
        except asyncio.LimitOverrunError as error:
            raise Refused(431, "a header line is too long") from error
        total += len(raw)
        if total > MAX_HEADER_BYTES or len(headers) >= MAX_HEADERS:
            raise Refused(431, "the request head is too large")
        if raw == b"\r\n":
            break
        name, sep, value = raw[:-2].decode("latin-1").partition(":")
        if not sep or not TOKEN.fullmatch(name):
            raise Refused(400, "a header name must be an HTTP token, followed by a colon")
        value = value.strip(" \t")
        if not FIELD_VALUE.fullmatch(value):
            raise Refused(400, "a header value may hold no control character (CR, LF, NUL, ...)")
        headers.append((name.lower(), value))
    names = [name for name, _ in headers]
    for name in sorted(SINGLE_HEADERS):
        if names.count(name) > 1:
            raise Refused(400, f"more than one {name} header")
    return Request(method=method, target=target, headers=headers)


def forwarded_headers(request: Request) -> list[tuple[str, str]]:
    """The client's headers that go upstream: an allowlist, each value checked."""
    forwarded: list[tuple[str, str]] = []
    for name in FORWARDED_HEADERS:
        for value in request.header(name):  # at most one: read_request refuses repeats
            if len(value) > MAX_FORWARDED_VALUE:
                raise Refused(400, f"the {name} header is too long")
            if name == "anthropic-version" and not API_VERSION.fullmatch(value):
                raise Refused(400, "anthropic-version must be a date such as 2023-06-01")
            if name == "anthropic-beta":
                betas = [beta.strip() for beta in value.split(",") if beta.strip()]
                for beta in betas:
                    if beta not in ALLOWED_BETAS:
                        raise Refused(
                            403, f"the beta {beta[:80]!r} is not allowed through this proxy"
                        )
                if not betas:
                    continue
                value = ",".join(betas)
            forwarded.append((name, value))
    stainless = [(n, v) for n, v in request.headers if n.startswith(STAINLESS_PREFIX)]
    if len(stainless) > MAX_STAINLESS_HEADERS:
        raise Refused(400, "too many x-stainless headers")
    for name, value in stainless:
        if len(value) > MAX_STAINLESS_VALUE:
            raise Refused(400, f"the {name} header is too long")
        forwarded.append((name, value))
    return forwarded


def _host_name(value: str) -> str:
    host = value.strip().lower()
    if host.startswith("["):
        return host
    name, _, port = host.rpartition(":")
    return name if name and port.isdigit() else host


class Proxy:
    def __init__(
        self, *, key: str, model: str, cap_usd: Decimal, ssl_context: ssl.SSLContext
    ) -> None:
        self.key = key
        self.model = model
        self.cap_usd = cap_usd
        self.ssl_context = ssl_context
        self.spent_usd = Decimal(0)
        self.in_flight_usd = Decimal(0)
        self.in_flight = 0
        self.last_id = 0
        self.use = dict.fromkeys(("calls", *TOKENS), 0)
        self.lock = asyncio.Lock()

    def record(self, event: str, **fields: Any) -> None:
        """Log an event with the spend so far and the amount committed.

        Committed is the spend plus the worst case of every request in flight. Each change
        to either is followed at once, with no await between, by a line.
        """
        log(
            event,
            **fields,
            spent_usd=str(self.spent_usd),
            committed_usd=str(self.spent_usd + self.in_flight_usd),
        )

    def stop(self) -> None:
        """Write the last line and end the process, with nothing in between: no request can
        start after the total, and no other line can follow it."""
        try:
            self.record("stopped", use=self.use)
        finally:
            os._exit(0)

    def _count(self, path: str, usage: dict[str, Any]) -> None:
        """Counting the tokens of a prompt is a request too, but not a call to the model."""
        if path != "/v1/messages":
            return
        self.use["calls"] += 1
        for name, theirs in TOKENS.items():
            value = usage.get(theirs)
            self.use[name] += value if isinstance(value, int) else 0

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        request: Request | None = None
        try:
            request = await read_request(reader)
            await self.route(request, reader, writer)
        except Refused as refusal:
            self.record(
                "refused",
                status=refusal.status,
                reason=refusal.reason,
                method=request.method[:16] if request else None,
                target=request.target[:200] if request else None,
            )
            await respond(writer, refusal.status, {"type": "error", "error": refusal.reason})
        except (ConnectionError, asyncio.IncompleteReadError, TimeoutError):
            pass
        except Exception as error:  # never die on a request; say what went wrong
            self.record("error", reason=type(error).__name__, detail=str(error)[:300])
            await respond(writer, 500, {"type": "error", "error": "the egress proxy failed"})
        finally:
            writer.close()
            with contextlib.suppress(ConnectionError, OSError):
                await writer.wait_closed()

    async def route(
        self, request: Request, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        if request.method == "CONNECT":
            raise Refused(405, "CONNECT is refused: this is not a forward proxy")
        if not request.target.startswith("/"):
            raise Refused(403, "absolute URLs are refused: requests go to api.anthropic.com only")
        hosts = request.header("host")
        if len(hosts) != 1:
            raise Refused(400, "a request needs exactly one Host header")
        if _host_name(hosts[0]) not in ALLOWED_HOST_HEADERS:
            raise Refused(
                403,
                f"host {hosts[0][:100]!r} is refused: this proxy reaches api.anthropic.com only",
            )
        path, _, query = request.target.partition("?")
        if request.method == "GET" and path == "/healthz":
            await respond(writer, 200, {"status": "ok", "spent_usd": str(self.spent_usd)})
            return
        if request.method != "POST" or path not in PATHS:
            raise Refused(403, "only POST /v1/messages and /v1/messages/count_tokens are forwarded")
        if query not in ALLOWED_QUERIES:
            raise Refused(403, "query parameters other than beta=true are refused")
        headers = forwarded_headers(request)
        if request.header("transfer-encoding"):
            raise Refused(411, "a request body needs a Content-Length")
        lengths = request.header("content-length")
        if len(lengths) != 1 or not lengths[0].isdigit():
            raise Refused(411, "a request body needs one valid Content-Length")
        size = int(lengths[0])
        if size > MAX_BODY:
            raise Refused(413, "the request body is too large")
        request.body = await reader.readexactly(size)
        try:
            body = json.loads(request.body)
        except (ValueError, UnicodeDecodeError) as error:
            raise Refused(400, "the request body is not JSON") from error
        if not isinstance(body, dict):
            raise Refused(400, "the request body is not a JSON object")
        checked = check_body(path, body, model=self.model, size=size)
        async with self.lock:
            if self.in_flight >= MAX_IN_FLIGHT:
                raise Refused(429, "too many requests in flight")
            if self.spent_usd + self.in_flight_usd + checked.worst_usd > self.cap_usd:
                raise Refused(
                    403,
                    f"session budget exhausted: ${self.spent_usd} spent of ${self.cap_usd}, "
                    f"and this request could cost up to ${checked.worst_usd:.4f}",
                )
            self.in_flight += 1
            self.in_flight_usd += checked.worst_usd
            self.last_id += 1
            request_id = self.last_id
            # Logged before a byte goes upstream: if the proxy is stopped from here on, the
            # host still charges this request at its worst case.
            self.record("admitted", id=request_id, path=path, worst_usd=str(checked.worst_usd))
        # Until the answer is metered, the request costs its worst case.
        cost, status, usage, metered = checked.worst_usd, 0, {}, False
        try:
            cost, status, usage, metered = await self.forward(request, headers, checked, writer)
        finally:
            async with self.lock:
                self.in_flight -= 1
                self.in_flight_usd -= checked.worst_usd
                self.spent_usd += cost
                self._count(path, usage)
                self.record(
                    "forwarded",
                    id=request_id,
                    path=path,
                    status=status,
                    cost_usd=str(cost),
                    metered=metered,
                    usage=usage,
                )

    async def forward(
        self,
        request: Request,
        headers: list[tuple[str, str]],
        checked: Checked,
        writer: asyncio.StreamWriter,
    ) -> tuple[Decimal, int, dict[str, Any], bool]:
        """Send the request upstream and stream the answer back; return what it cost."""
        try:
            up_reader, up_writer = await asyncio.wait_for(
                asyncio.open_connection(
                    UPSTREAM_HOST,
                    UPSTREAM_PORT,
                    ssl=self.ssl_context,
                    server_hostname=UPSTREAM_HOST,
                    limit=MAX_HEADER_BYTES,
                ),
                30,
            )
        except (OSError, TimeoutError, ssl.SSLError) as error:
            self.record(
                "upstream_unreachable", reason=type(error).__name__, detail=str(error)[:300]
            )
            await respond(
                writer, 502, {"type": "error", "error": "api.anthropic.com is unreachable"}
            )
            return Decimal(0), 502, {}, True
        try:
            return await self._exchange(request, headers, checked, writer, up_reader, up_writer)
        finally:
            up_writer.close()
            with contextlib.suppress(ConnectionError, OSError, ssl.SSLError):
                await up_writer.wait_closed()

    async def _exchange(
        self,
        request: Request,
        headers: list[tuple[str, str]],
        checked: Checked,
        writer: asyncio.StreamWriter,
        up_reader: asyncio.StreamReader,
        up_writer: asyncio.StreamWriter,
    ) -> tuple[Decimal, int, dict[str, Any], bool]:
        head = [f"POST {request.target} HTTP/1.1", f"host: {UPSTREAM_HOST}"]
        head += [f"{key}: {value}" for key, value in headers]
        head += [
            f"x-api-key: {self.key}",
            "content-type: application/json",
            f"content-length: {len(request.body)}",
            "accept-encoding: identity",
            "connection: close",
        ]
        # read_request and read_key already refused control characters; check the head as
        # sent all the same, since one CR or LF here would start a second request upstream.
        if any(not FIELD_VALUE.fullmatch(line) for line in head):
            raise Refused(400, "the request head holds a control character")
        up_writer.write(("\r\n".join(head) + "\r\n\r\n").encode("ascii") + request.body)
        await up_writer.drain()
        is_count = request.target.startswith("/v1/messages/count_tokens")
        try:
            status, reason, headers = await asyncio.wait_for(
                _response_head(up_reader), UPSTREAM_TIMEOUT
            )
        except (ValueError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
            self.record("upstream_error", reason="no valid response head")
            await respond(writer, 502, {"type": "error", "error": "bad upstream response"})
            return (Decimal(0) if is_count else checked.worst_usd), 502, {}, False
        content_type = next((v for k, v in headers if k == "content-type"), "")
        meter = Meter(streaming=content_type.startswith("text/event-stream"))
        out = [f"HTTP/1.1 {status} {reason}"]
        out += [f"{key}: {value}" for key, value in headers if key not in DROP_RESPONSE_HEADERS]
        out += ["transfer-encoding: chunked", "connection: close"]
        writer.write(("\r\n".join(out) + "\r\n\r\n").encode("latin-1"))
        complete = False
        body = contextlib.aclosing(_response_body(up_reader, headers))
        with contextlib.suppress(
            ConnectionError, asyncio.IncompleteReadError, TimeoutError, ValueError
        ):
            async with body as chunks:
                async for chunk in chunks:
                    meter.feed(chunk)
                    writer.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                    await writer.drain()
            complete = True
            writer.write(b"0\r\n\r\n")
            await writer.drain()
        meter.finish()
        price = PRICES[checked.model]
        if is_count:
            return Decimal(0), status, {}, True
        if meter.final and complete:
            return meter.cost(price), status, meter.usage, True
        if status != 200 and complete:
            return meter.cost(price), status, meter.usage, True
        # The usage never arrived (the stream broke): charge the worst case.
        return max(meter.cost(price), checked.worst_usd), status, meter.usage, False


async def _response_head(reader: asyncio.StreamReader) -> tuple[int, str, list[tuple[str, str]]]:
    line = (await reader.readuntil(b"\r\n")).decode("latin-1").rstrip("\r\n")
    version, _, rest = line.partition(" ")
    code, _, reason = rest.partition(" ")
    if not version.startswith("HTTP/1.") or not code.isdigit():
        raise ValueError("bad status line")
    headers: list[tuple[str, str]] = []
    total = len(line)
    while True:
        raw = (await reader.readuntil(b"\r\n")).decode("latin-1")
        total += len(raw)
        if total > MAX_HEADER_BYTES or len(headers) > MAX_HEADERS:
            raise ValueError("response head too large")
        if raw == "\r\n":
            return int(code), reason.strip()[:100] or "OK", headers
        name, _, value = raw.rstrip("\r\n").partition(":")
        if any(c in name for c in "\r\n") or any(c in value for c in "\r\n"):
            raise ValueError("bad header")
        headers.append((name.strip().lower(), value.strip()))


async def _response_body(
    reader: asyncio.StreamReader, headers: list[tuple[str, str]]
) -> AsyncIterator[bytes]:
    """The upstream body, de-chunked, as it arrives."""
    encoding = next((v.lower() for k, v in headers if k == "transfer-encoding"), "")
    length = next((v for k, v in headers if k == "content-length"), None)
    if "chunked" in encoding:
        while True:
            size_line = await asyncio.wait_for(reader.readuntil(b"\r\n"), UPSTREAM_TIMEOUT)
            size = int(size_line.split(b";")[0].strip(), 16)
            if size == 0:
                while (await reader.readuntil(b"\r\n")) != b"\r\n":
                    pass
                return
            yield await asyncio.wait_for(reader.readexactly(size), UPSTREAM_TIMEOUT)
            await reader.readexactly(2)
    elif length is not None:
        left = int(length)
        while left > 0:
            chunk = await asyncio.wait_for(reader.read(min(left, 65536)), UPSTREAM_TIMEOUT)
            if not chunk:
                raise asyncio.IncompleteReadError(b"", left)
            left -= len(chunk)
            yield chunk
    else:
        while chunk := await asyncio.wait_for(reader.read(65536), UPSTREAM_TIMEOUT):
            yield chunk


async def respond(writer: asyncio.StreamWriter, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload).encode("utf-8")
    reasons = {200: "OK", 400: "Bad Request", 403: "Forbidden", 405: "Method Not Allowed"}
    reasons |= {411: "Length Required", 413: "Content Too Large", 429: "Too Many Requests"}
    reasons |= {431: "Request Header Fields Too Large", 500: "Internal Server Error"}
    reasons |= {502: "Bad Gateway"}
    head = (
        f"HTTP/1.1 {status} {reasons.get(status, 'Error')}\r\n"
        "content-type: application/json\r\n"
        f"content-length: {len(body)}\r\n"
        "connection: close\r\n\r\n"
    )
    with contextlib.suppress(ConnectionError):
        writer.write(head.encode("ascii") + body)
        await writer.drain()


def read_key(path: str) -> str:
    with open(path, encoding="utf-8") as handle:
        key = handle.read().strip()
    if not key or not set(key) <= TOKEN_CHARS or len(key) > 512:
        raise ValueError("the key file must hold one API key and nothing else")
    return key


async def serve(args: argparse.Namespace) -> None:
    key = read_key(args.key_file)
    proxy = Proxy(
        key=key,
        model=args.model,
        cap_usd=Decimal(args.session_cap_usd),
        ssl_context=ssl.create_default_context(),
    )
    with contextlib.suppress(FileNotFoundError):
        os.unlink(args.socket)
    server = await asyncio.start_unix_server(proxy.handle, path=args.socket, limit=MAX_HEADER_BYTES)
    os.chmod(args.socket, 0o600)
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, proxy.stop)
    proxy.record(
        "listening",
        socket=args.socket,
        model=args.model,
        session_cap_usd=args.session_cap_usd,
        last_line="stopped",  # the gate starts no session with a proxy that does not say this
    )
    async with server:
        await server.serve_forever()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--socket", default="/run/egress/proxy.sock")
    parser.add_argument("--key-file", default="/run/secrets/anthropic_api_key")
    parser.add_argument("--model", required=True)
    parser.add_argument("--session-cap-usd", required=True)
    args = parser.parse_args(argv)
    if args.model not in PRICES:
        log("config_error", reason=f"no price for model {args.model!r}; known: {sorted(PRICES)}")
        return 2
    try:
        cap = Decimal(args.session_cap_usd)
    except ArithmeticError:
        cap = Decimal(0)
    if not cap.is_finite() or cap <= 0:
        log("config_error", reason="the session cap must be a positive number")
        return 2
    try:
        asyncio.run(serve(args))
    except (OSError, ValueError) as error:
        # Never print the error's text for the key file: it could quote the file.
        log("config_error", reason=type(error).__name__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())

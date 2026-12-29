"""The repair agent's sandbox: one egress proxy and one runner container per session.

ADR-0015 records the design; docs/repair-agent.md explains it. In short:

- The **runner** starts with no network at all (`--network none`), a read-only root
  filesystem, every capability dropped, as a non-root user. The incident bundle is
  mounted read-only; the workspace is in memory. Its one way out is a unix socket, on a
  volume only it and its proxy mount, to the egress proxy.
- The **egress proxy** alone holds the API key (a file mounted read-only), forwards only
  Messages API calls to `api.anthropic.com`, refuses server-side tools, meters the spend
  and stops the session at its cap. It logs its spend on stdout, which the host reads.
- The **tool channel** is the runner's standard input and output: one JSON object per
  line. The host answers `fetch_page` and `propose_patch` calls through a `ToolHandler`
  and treats every line as hostile.

`run_budgeted_session` wraps a session in the kill switch and the budget (lawc.healer.budget).
"""

import asyncio
import contextlib
import json
import logging
import os
import re
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from pathlib import Path
from typing import Any, Self
from uuid import uuid4

from sqlalchemy.exc import SQLAlchemyError

from lawc.config import Settings
from lawc.db.models.healer import SessionEnd
from lawc.healer.budget import AgentBudget, ModelUse, Reservation
from lawc.healer.record import StepLog, for_the_log, kind_of, storable
from lawc.healer.tools import ToolHandler, ToolReply

log = logging.getLogger(__name__)

LABEL = "lawc.healer.session"
EGRESS_DIR = "/run/egress"
PROXY_SOCKET = f"{EGRESS_DIR}/proxy.sock"
KEY_PATH = "/run/secrets/anthropic_api_key"
UPSTREAM_CA_PATH = "/run/secrets/upstream-ca.pem"
# The largest line either side of the channel may send: a page or a diff, with room.
MAX_LINE = 8 * 1024 * 1024
MAX_CALLS = 500
MAX_EVENTS = 2000
EVENT_TEXT = 2000
# How long the settlement of a session is tried again when the database does not take it.
SETTLE_FOR_SECONDS = 300.0
SETTLE_AGAIN_SECONDS = 10.0
SETTLE_SECONDS = 30.0
# A Docker host user for root workers: the sandbox never runs anything as root.
FALLBACK_USER = "10001:10001"
_SESSION_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


class AgentDisabledError(RuntimeError):
    """The kill switch is off (`LAWC_HEALER_ENABLED=false`)."""


class SandboxConfigError(ValueError):
    """The sandbox's settings cannot start a session."""


class SandboxError(RuntimeError):
    """A Docker command the sandbox depends on failed."""


class SessionStatus(StrEnum):
    FINISHED = "finished"  # the agent ended its turn and the runner exited cleanly
    FAILED = "failed"  # the runner, the proxy or the channel failed
    TIMEOUT = "timeout"  # the session ran past its timeout and was killed


@dataclass(frozen=True)
class DockerResult:
    returncode: int
    stdout: bytes
    stderr: bytes


class DockerCLI:
    """The `docker` command line, run as a subprocess (no Docker SDK dependency)."""

    def __init__(self, executable: str = "docker") -> None:
        self.executable = executable

    async def run(
        self, args: Sequence[str], *, timeout: float = 60, check: bool = True
    ) -> DockerResult:
        """Run `docker <args>` to completion. Raises SandboxError on failure if `check`."""
        process = await asyncio.create_subprocess_exec(
            self.executable,
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
        except TimeoutError:
            process.kill()
            await process.wait()
            msg = f"docker {args[0] if args else ''} timed out after {timeout:g} s"
            raise SandboxError(msg) from None
        result = DockerResult(process.returncode or 0, stdout, stderr)
        if check and result.returncode != 0:
            detail = stderr.decode("utf-8", errors="replace").strip()[-2000:]
            msg = f"docker {args[0] if args else ''} failed ({result.returncode}): {detail}"
            raise SandboxError(msg)
        return result

    async def start(self, args: Sequence[str]) -> asyncio.subprocess.Process:
        """Start `docker <args>` with its standard streams piped (the runner)."""
        return await asyncio.create_subprocess_exec(
            self.executable,
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=MAX_LINE,
        )


def host_user() -> str:
    """The containers' `uid:gid`: this process's, unless it is root."""
    uid, gid = os.getuid(), os.getgid()
    if uid == 0:
        return FALLBACK_USER
    return f"{uid}:{gid}"


def _mount_path(path: Path, what: str) -> str:
    text = str(path)
    if not path.is_absolute():
        msg = f"{what} must be an absolute path on the Docker host, got {text!r}"
        raise SandboxConfigError(msg)
    if "," in text or "\n" in text:
        msg = f"{what} cannot contain a comma or a newline: {text!r}"
        raise SandboxConfigError(msg)
    return text


@dataclass(frozen=True)
class SandboxConfig:
    """How sessions run. `from_settings` builds it from `LAWC_HEALER_*`.

    `upstream_ca_file` is for tests only: the proxy then trusts that CA (and no other) for
    `api.anthropic.com`, so a stub model server can stand in for Anthropic.
    """

    runner_image: str
    proxy_image: str
    api_key_file: Path
    model: str
    session_cap_usd: Decimal
    max_turns: int
    timeout_seconds: float
    egress_network: str = "bridge"
    user: str = field(default_factory=host_user)
    upstream_ca_file: Path | None = None
    name_prefix: str = "lawc-agent"

    def __post_init__(self) -> None:
        _mount_path(self.api_key_file, "LAWC_HEALER_API_KEY_FILE")
        if self.upstream_ca_file is not None:
            _mount_path(self.upstream_ca_file, "the upstream CA file")
        if self.session_cap_usd <= 0:
            msg = "the session cap must be positive"
            raise SandboxConfigError(msg)

    @classmethod
    def from_settings(cls, settings: Settings) -> Self:
        if not settings.healer_api_key_file:
            msg = (
                "LAWC_HEALER_API_KEY_FILE is not set: the egress proxy needs the path of the "
                "API key's file on the Docker host (docs/repair-agent.md §8)"
            )
            raise SandboxConfigError(msg)
        return cls(
            runner_image=settings.healer_runner_image,
            proxy_image=settings.healer_proxy_image,
            api_key_file=Path(settings.healer_api_key_file),
            model=settings.healer_model,
            session_cap_usd=settings.healer_session_cap_usd,
            max_turns=settings.healer_max_turns,
            timeout_seconds=float(settings.healer_session_timeout_seconds),
            egress_network=settings.healer_egress_network,
        )


@dataclass(frozen=True)
class SessionRequest:
    """One session: the source, the bundle (a path on the Docker host) and the task."""

    source_key: str
    bundle_dir: Path
    prompt: str
    hosts: tuple[str, ...] = ()
    session_key: str = field(default_factory=lambda: uuid4().hex)
    # What it is for, as the record of the session says it (docs/repair-agent.md §7.1).
    incident_key: str | None = None
    attempt: int | None = None

    def __post_init__(self) -> None:
        if not _SESSION_KEY.match(self.session_key):
            msg = f"invalid session key {self.session_key!r}"
            raise ValueError(msg)
        if not re.fullmatch(r"[a-z][a-z0-9_]*", self.source_key):
            msg = f"invalid source key {self.source_key!r}"
            raise ValueError(msg)
        _mount_path(self.bundle_dir, "the bundle directory")


@dataclass(frozen=True)
class SessionNames:
    """The Docker objects of one session, all labelled `lawc.healer.session=<key>`."""

    key: str
    proxy: str
    runner: str
    volume: str


@dataclass(frozen=True)
class SessionResult:
    """How a session ended. The proposal, if any, is on the `ToolHandler` (`HostTools`)."""

    session_key: str
    status: SessionStatus
    # What the proxy metered; None when its log could not be read (charge the cap).
    spent_usd: Decimal | None
    detail: str
    exit_code: int | None = None
    result: Mapping[str, Any] = field(default_factory=dict)
    transcript: tuple[Mapping[str, Any], ...] = ()
    # The calls and tokens the proxy counted; None when its log could not be read.
    use: ModelUse | None = None


StepSink = Callable[[Any], None]
"""Takes each step of a session as it comes in. It must not wait and must not fail."""


def _clip(value: Any) -> Any:
    """A transcript value with every string cut to EVENT_TEXT characters."""
    if isinstance(value, str):
        return value if len(value) <= EVENT_TEXT else value[:EVENT_TEXT] + " [cut]"
    if isinstance(value, Mapping):
        return {str(key)[:100]: _clip(item) for key, item in list(value.items())[:50]}
    if isinstance(value, list):
        return [_clip(item) for item in value[:50]]
    if isinstance(value, bool | int | float) or value is None:
        return value
    return str(value)[:EVENT_TEXT]


class _Channel:
    """The host end of the runner's stdio channel for one session."""

    def __init__(
        self,
        process: asyncio.subprocess.Process,
        tools: ToolHandler,
        on_step: StepSink | None = None,
    ) -> None:
        if process.stdin is None or process.stdout is None:
            msg = "the runner must be started with its standard input and output piped"
            raise SandboxError(msg)
        self._stdin = process.stdin
        self._stdout = process.stdout
        self._tools = tools
        self._on_step = on_step
        self._write_lock = asyncio.Lock()
        self._calls: set[asyncio.Task[None]] = set()
        self.calls = 0
        self.transcript: list[Mapping[str, Any]] = []
        self.result: Mapping[str, Any] | None = None
        self.error: str | None = None

    async def send(self, message: Mapping[str, Any]) -> None:
        line = json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n"
        async with self._write_lock:
            try:
                self._stdin.write(line)
                await self._stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                log.debug("the runner closed its standard input")

    def close(self) -> None:
        if not self._stdin.is_closing():
            self._stdin.close()

    async def serve(self) -> None:
        """Answer calls until the runner closes its output or breaks the protocol."""
        try:
            while True:
                try:
                    line = await self._stdout.readuntil(b"\n")
                except asyncio.IncompleteReadError as eof:
                    if eof.partial.strip():
                        self.error = "the runner's last line was cut off"
                    return
                except asyncio.LimitOverrunError:
                    self.error = f"the runner sent a line longer than {MAX_LINE} bytes"
                    return
                if not self._dispatch(line):
                    return
        finally:
            for task in self._calls:
                task.cancel()
            await asyncio.gather(*self._calls, return_exceptions=True)

    def _dispatch(self, line: bytes) -> bool:
        try:
            message = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            self.error = "the runner sent a line that is not JSON"
            return False
        if not isinstance(message, dict):
            self.error = "the runner sent a line that is not a JSON object"
            return False
        kind = message.get("type")
        if kind == "call":
            return self._call(message)
        if kind == "event":
            step = _clip(message.get("event"))
            if len(self.transcript) < MAX_EVENTS:
                self.transcript.append(step)
            if self._on_step is not None:
                self._on_step(step)
            return True
        if kind == "result":
            self.result = _clip(message)
            return True
        self.error = f"the runner sent an unknown message type {str(kind)[:40]!r}"
        return False

    def _call(self, message: Mapping[str, Any]) -> bool:
        call_id, tool, payload = message.get("id"), message.get("tool"), message.get("input")
        if not (isinstance(call_id, str) and 0 < len(call_id) <= 64):
            self.error = "the runner sent a call without a valid id"
            return False
        if not (isinstance(tool, str) and 0 < len(tool) <= 64) or not isinstance(payload, dict):
            self.error = "the runner sent a call without a valid tool and input"
            return False
        self.calls += 1
        if self.calls > MAX_CALLS:
            self.error = f"the runner made more than {MAX_CALLS} tool calls"
            return False
        task = asyncio.create_task(self._answer(call_id, tool, payload))
        self._calls.add(task)
        task.add_done_callback(self._calls.discard)
        return True

    async def _answer(self, call_id: str, tool: str, payload: Mapping[str, Any]) -> None:
        try:
            reply = await self._tools.handle(tool, payload)
        except Exception as error:
            log.error("a host tool failed", extra={"tool": tool, **for_the_log(error)})
            reply = ToolReply(ok=False, text=f"the host failed to run {tool}")
        await self.send({"type": "reply", "id": call_id, "ok": reply.ok, "text": reply.text})


class Sandbox:
    """Runs repair-agent sessions in Docker. One instance can run sessions concurrently."""

    def __init__(self, config: SandboxConfig, *, docker: DockerCLI | None = None) -> None:
        self.config = config
        self.docker = docker or DockerCLI()

    def names(self, session_key: str) -> SessionNames:
        base = f"{self.config.name_prefix}-{session_key}"
        return SessionNames(
            key=session_key, proxy=f"{base}-proxy", runner=f"{base}-runner", volume=f"{base}-egress"
        )

    def proxy_args(self, names: SessionNames) -> list[str]:
        """`docker run` arguments for the session's egress proxy (detached)."""
        config = self.config
        args = [
            "run",
            "--detach",
            "--name",
            names.proxy,
            "--label",
            f"{LABEL}={names.key}",
            "--network",
            config.egress_network,
            "--read-only",
            "--tmpfs",
            "/tmp:rw,size=16m,mode=1777",  # noqa: S108 - a tmpfs inside the container
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            "64",
            "--memory",
            "256m",
            "--cpus",
            "1",
            "--user",
            config.user,
            "--mount",
            f"type=volume,source={names.volume},target={EGRESS_DIR}",
            "--mount",
            f"type=bind,source={_mount_path(config.api_key_file, 'the key file')},"
            f"target={KEY_PATH},readonly",
        ]
        if config.upstream_ca_file is not None:
            args += [
                "--mount",
                f"type=bind,source={_mount_path(config.upstream_ca_file, 'the CA file')},"
                f"target={UPSTREAM_CA_PATH},readonly",
                "--env",
                f"SSL_CERT_FILE={UPSTREAM_CA_PATH}",
            ]
        return [
            *args,
            config.proxy_image,
            "--socket",
            PROXY_SOCKET,
            "--key-file",
            KEY_PATH,
            "--model",
            config.model,
            "--session-cap-usd",
            str(config.session_cap_usd),
        ]

    def runner_args(
        self, names: SessionNames, bundle_dir: Path, command: Sequence[str] = ()
    ) -> list[str]:
        """`docker run` arguments for the runner: no network, read-only, no capabilities.

        `command` replaces the image's command (tests run probes with it).
        """
        config = self.config
        return [
            "run",
            "--rm",
            "--interactive",
            "--name",
            names.runner,
            "--label",
            f"{LABEL}={names.key}",
            "--network",
            "none",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,size=256m,mode=1777",  # noqa: S108 - a tmpfs inside the container
            "--tmpfs",
            "/home/agent:rw,size=64m,mode=1777",
            "--tmpfs",
            "/workspace:rw,size=512m,mode=1777",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            "512",
            "--memory",
            "2g",
            "--cpus",
            "2",
            "--init",
            "--user",
            config.user,
            "--env",
            "HOME=/home/agent",
            "--mount",
            f"type=bind,source={_mount_path(bundle_dir, 'the bundle directory')},"
            "target=/bundle,readonly",
            "--mount",
            f"type=volume,source={names.volume},target={EGRESS_DIR},readonly",
            config.runner_image,
            *command,
        ]

    async def start_proxy(self, names: SessionNames, *, ready_timeout: float = 30) -> None:
        """Create the session's volume, start its proxy and wait until it listens."""
        await self.docker.run(["volume", "create", "--label", f"{LABEL}={names.key}", names.volume])
        await self.docker.run(self.proxy_args(names))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + ready_timeout
        while True:
            logs = await self.docker.run(["logs", names.proxy], check=False)
            if any(event.get("event") == "listening" for event in _json_lines(logs.stdout)):
                return
            state = await self.docker.run(
                ["inspect", "--format", "{{.State.Running}}", names.proxy], check=False
            )
            if state.stdout.strip() == b"false":
                detail = (logs.stdout + logs.stderr).decode("utf-8", errors="replace")[-2000:]
                msg = f"the egress proxy exited before it was ready: {detail}"
                raise SandboxError(msg)
            if loop.time() > deadline:
                msg = f"the egress proxy was not ready after {ready_timeout:g} s"
                raise SandboxError(msg)
            await asyncio.sleep(0.1)

    async def proxy_account(self, names: SessionNames) -> tuple[Decimal | None, ModelUse | None]:
        """What the session may have cost, and its calls and tokens, from the proxy's log.

        The cost is the `committed_usd` of the log's last line: the metered spend plus the
        worst case of every request still in flight when the proxy stopped. The proxy logs
        each request as admitted before it forwards it, so this never under-counts. Read it
        after `halt`, so no request can start after it. None (unreadable, or a proxy that
        never logged a line) makes the caller charge the whole reservation.
        """
        try:
            logs = await self.docker.run(["logs", names.proxy], check=False)
        except SandboxError:
            return None, None
        if logs.returncode != 0:
            return None, None
        events = _json_lines(logs.stdout)
        committed: Decimal | None = None
        for event in events:
            try:
                value = Decimal(str(event["committed_usd"]))
            except (KeyError, InvalidOperation, ValueError):
                continue
            if value.is_finite() and value >= 0:
                committed = value
        return committed, _model_use(events) if committed is not None else None

    async def proxy_spend(self, names: SessionNames) -> Decimal | None:
        """The cost alone (`proxy_account`)."""
        return (await self.proxy_account(names))[0]

    async def halt(self, names: SessionNames) -> None:
        """Kill the session's containers, keeping the proxy's log. Never raises."""
        with contextlib.suppress(SandboxError):
            await self.docker.run(["kill", names.runner, names.proxy], check=False)

    async def stop(self, names: SessionNames) -> None:
        """Remove the session's containers and volume. Never raises."""
        with contextlib.suppress(SandboxError):
            await self.docker.run(["rm", "--force", names.runner, names.proxy], check=False)
        with contextlib.suppress(SandboxError):
            await self.docker.run(["volume", "rm", "--force", names.volume], check=False)

    def start_message(self, request: SessionRequest) -> dict[str, Any]:
        return {
            "type": "start",
            "session_key": request.session_key,
            "source_key": request.source_key,
            "hosts": list(request.hosts),
            "prompt": request.prompt,
            "model": self.config.model,
            "max_turns": self.config.max_turns,
            "max_budget_usd": float(self.config.session_cap_usd),
        }

    async def run(
        self, request: SessionRequest, tools: ToolHandler, *, on_step: StepSink | None = None
    ) -> SessionResult:
        """Run one session to its end and clean up after it, whatever happens."""
        names = self.names(request.session_key)
        log.info(
            "repair agent session starting",
            extra={"source": request.source_key, "session_key": names.key},
        )
        try:
            await self.start_proxy(names)
            result = await self._run_runner(names, request, tools, on_step)
        except SandboxError as error:
            result = SessionResult(names.key, SessionStatus.FAILED, None, str(error))
        finally:
            spent: Decimal | None = None
            use: ModelUse | None = None
            try:
                # Kill first: then no request can start after the log is read.
                await self.halt(names)
                spent, use = await self.proxy_account(names)
            finally:
                # Always: the proxy holds the key, and the volume its socket.
                await self.stop(names)
        result = SessionResult(
            session_key=result.session_key,
            status=result.status,
            spent_usd=spent,
            detail=result.detail,
            exit_code=result.exit_code,
            result=result.result,
            transcript=result.transcript,
            use=use,
        )
        log.info(
            "repair agent session ended",
            extra={
                "source": request.source_key,
                "session_key": names.key,
                "status": result.status.value,
                "spent_usd": str(spent),
            },
        )
        return result

    async def _run_runner(
        self,
        names: SessionNames,
        request: SessionRequest,
        tools: ToolHandler,
        on_step: StepSink | None = None,
    ) -> SessionResult:
        process = await self.docker.start(self.runner_args(names, request.bundle_dir))
        channel = _Channel(process, tools, on_step)
        stderr_tail: deque[str] = deque(maxlen=50)
        drain = asyncio.create_task(_drain(process, stderr_tail))
        status = SessionStatus.FAILED
        try:
            await channel.send(self.start_message(request))
            async with asyncio.timeout(self.config.timeout_seconds):
                await channel.serve()
                if channel.error is None:
                    await process.wait()  # it exits after sending its result
        except TimeoutError:
            status = SessionStatus.TIMEOUT
        finally:
            channel.close()
            if process.returncode is None:
                with contextlib.suppress(SandboxError):
                    await self.docker.run(["rm", "--force", names.runner], check=False)
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(drain, 5)
        result = channel.result or {}
        if status is SessionStatus.TIMEOUT:
            detail = f"the session ran past {self.config.timeout_seconds:g} s and was stopped"
        elif channel.error is not None:
            detail = channel.error
        elif result.get("status") == "finished" and process.returncode == 0:
            status = SessionStatus.FINISHED
            detail = str(result.get("detail", "the agent finished"))
        else:
            detail = str(result.get("detail") or "the runner ended without a result")
            if stderr_tail:
                detail += f"; runner stderr: {' | '.join(stderr_tail)[-1000:]}"
        return SessionResult(
            session_key=names.key,
            status=status,
            spent_usd=None,
            detail=detail,
            exit_code=process.returncode,
            result=result,
            transcript=tuple(channel.transcript),
        )


async def _drain(process: asyncio.subprocess.Process, tail: deque[str]) -> None:
    """Read the runner's stderr into the log and keep its last lines."""
    if process.stderr is None:
        return
    while True:
        try:
            line = await process.stderr.readline()
        except ValueError:  # a line past the stream limit: skip it
            continue
        if not line:
            return
        text = line.decode("utf-8", errors="replace").rstrip()[:500]
        tail.append(text)
        log.debug("runner: %s", text)


def _json_lines(data: bytes) -> list[dict[str, Any]]:
    events = []
    for line in data.splitlines():
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, UnicodeDecodeError):
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def _model_use(events: Sequence[Mapping[str, Any]]) -> ModelUse:
    """The calls to the model that the proxy forwarded, and their tokens. Counting the
    tokens of a prompt is a request too, but not a call: it is free and answers nothing."""
    calls = 0
    tokens = dict.fromkeys(
        (
            "input_tokens",
            "output_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
        ),
        0,
    )
    for event in events:
        path = str(event.get("path", "")).partition("?")[0]
        if event.get("event") != "forwarded" or path != "/v1/messages":
            continue
        calls += 1
        usage = event.get("usage")
        for name in tokens:
            value = usage.get(name) if isinstance(usage, Mapping) else None
            if isinstance(value, int) and value > 0:
                tokens[name] += value
    return ModelUse(
        calls=calls,
        input_tokens=tokens["input_tokens"],
        output_tokens=tokens["output_tokens"],
        cache_read_tokens=tokens["cache_read_input_tokens"],
        cache_write_tokens=tokens["cache_creation_input_tokens"],
    )


_ENDS = {
    SessionStatus.FINISHED: SessionEnd.FINISHED,
    SessionStatus.FAILED: SessionEnd.FAILED,
    SessionStatus.TIMEOUT: SessionEnd.TIMEOUT,
}


async def _settle(
    budget: AgentBudget, reservation: Reservation, result: SessionResult | None, *, stopped: bool
) -> None:
    """Settle the session, and keep trying for a while when the database is away. After that
    the row stays `running`, and is settled at its whole cap once it is stale. A worker that
    stops tries once: it has no time left, and its stop must not turn into another error."""
    known = result is not None and result.spent_usd is not None
    spent = result.spent_usd if result is not None else None
    ended = SessionEnd.STOPPED if stopped else SessionEnd.FAILED
    loop = asyncio.get_running_loop()
    deadline = loop.time() + SETTLE_FOR_SECONDS
    while True:
        try:
            async with asyncio.timeout(SETTLE_SECONDS):
                await budget.settle(
                    reservation,
                    spent_usd=reservation.reserved_usd if spent is None else spent,
                    failed=result is None or result.status is not SessionStatus.FINISHED,
                    spent_is_cap=not known,
                    ended=_ENDS[result.status] if result is not None else ended,
                    detail=storable(result.detail) if result is not None else None,
                    use=result.use if result is not None else None,
                )
            return
        except (SQLAlchemyError, OSError) as error:  # TimeoutError is an OSError
            log.warning(
                "repair agent session not settled yet: %s",
                kind_of(error),
                extra={"session_key": reservation.session_key},
            )
            if stopped:
                return
            if loop.time() + SETTLE_AGAIN_SECONDS > deadline:
                raise
            await asyncio.sleep(SETTLE_AGAIN_SECONDS)


async def run_budgeted_session(
    request: SessionRequest,
    tools: ToolHandler,
    *,
    settings: Settings,
    budget: AgentBudget,
    sandbox: Sandbox,
) -> SessionResult:
    """One session behind the kill switch and the budget.

    Raises AgentDisabledError when the agent is switched off and BudgetExhaustedError
    when the session would pass the monthly cap; in both cases no container starts. The
    reservation is settled with the proxy's metered spend, or with the whole cap when the
    spend is unknown. The steps are saved while it runs (`lawc.healer.record`).
    """
    if not settings.healer_enabled:
        msg = "the repair agent is switched off (LAWC_HEALER_ENABLED=false)"
        raise AgentDisabledError(msg)
    reservation = await budget.reserve(
        source_key=request.source_key,
        model=sandbox.config.model,
        session_key=request.session_key,
        incident_key=request.incident_key,
        attempt=request.attempt,
    )
    steps = StepLog(budget.sessions, reservation.session_key)
    result: SessionResult | None = None
    stopped = False
    try:
        async with steps.saving():
            result = await sandbox.run(request, tools, on_step=steps.add)
    except asyncio.CancelledError:
        stopped = True  # the worker stops
        raise
    finally:
        # The money first: it must arrive also when the steps do not.
        try:
            await _settle(budget, reservation, result, stopped=stopped)
        finally:
            await steps.finish()
    return result

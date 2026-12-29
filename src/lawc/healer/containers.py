"""The containers of a repair session, and the Docker commands for them (ADR-0015, ADR-0021).

Only the agent gate uses this module (`lawc.healer.gate`). It imports no database code, no
HTTP client and nothing of the agent's, so what holds the Docker socket stays small.

- The **runner** has no network at all (`--network none`), a read-only root filesystem, no
  capabilities and a user of its own. The bundle is mounted read-only; the workspace is in
  memory. Its one way out is a unix socket, on a volume only it and its proxy mount.
- The **egress proxy** alone holds the API key (a file mounted read-only), forwards only
  Messages API calls to `api.anthropic.com`, meters the spend and stops the session at its
  cap. It logs its spend on stdout, which `account` reads.
- The **replay** parses the golden fixtures with the patched code: no network, no key.

Every container ends by itself after `lifetime_seconds`, also when the gate is gone.
"""

import asyncio
import contextlib
import json
import logging
import os
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Self

from lawc.config import GateSettings

log = logging.getLogger(__name__)

LABEL = "lawc.healer.session"
OWNER_LABEL = "lawc.healer.gate"
EGRESS_DIR = "/run/egress"
PROXY_SOCKET = f"{EGRESS_DIR}/proxy.sock"
KEY_PATH = "/run/secrets/anthropic_api_key"
UPSTREAM_CA_PATH = "/run/secrets/upstream-ca.pem"
RUNNER_COMMAND = ("/opt/runner/bin/python", "-m", "agent_runner")
REPLAY_PYTHON = "/opt/lawc/bin/python"
# The user of the containers: not the worker's (10001), and not the gate's (10002), so what
# breaks out of a container is neither, and only this user has to read the API key's file.
SANDBOX_USER = "10003:10003"
FALLBACK_USER = "10001:10001"
# How long after the session's own limit a container ends by itself.
LIFETIME_MARGIN = 300
SESSION_KEY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
SOURCE_KEY = re.compile(r"[a-z][a-z0-9_]{0,63}")
NONCE = re.compile(r"[0-9a-f]{32}")
# What Docker keeps of a container's output on the disk. The proxy's last line holds the cost,
# so a longer log loses only its oldest calls.
_LOG_LIMITS = ("--log-driver", "json-file", "--log-opt", "max-size=10m", "--log-opt", "max-file=3")
_LINE = 1024 * 1024


class SandboxConfigError(ValueError):
    """The sandbox's settings cannot start a session."""


class SandboxError(RuntimeError):
    """A Docker command the sandbox depends on failed."""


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
        what = f"docker {args[0] if args else ''}"
        try:
            process = await asyncio.create_subprocess_exec(
                self.executable,
                *args,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as error:
            msg = f"{what} could not start: {error}"
            raise SandboxError(msg) from None
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
        except TimeoutError:
            msg = f"{what} timed out after {timeout:g} s"
            raise SandboxError(msg) from None
        finally:
            await end(process, process.stdout, process.stderr)
        result = DockerResult(process.returncode or 0, stdout, stderr)
        if check and result.returncode != 0:
            detail = stderr.decode("utf-8", errors="replace").strip()[-2000:]
            msg = f"{what} failed ({result.returncode}): {detail}"
            raise SandboxError(msg)
        return result

    async def start(self, args: Sequence[str]) -> asyncio.subprocess.Process:
        """Start `docker <args>` with its standard streams piped."""
        try:
            return await asyncio.create_subprocess_exec(
                self.executable,
                *args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=_LINE,
            )
        except OSError as error:
            msg = f"docker {args[0] if args else ''} could not start: {error}"
            raise SandboxError(msg) from None

    async def lines(self, args: Sequence[str], *, timeout: float = 60) -> AsyncIterator[bytes]:
        """The standard output of `docker <args>` line by line, never all of it in memory. A
        line past 1 MiB is skipped. Raises SandboxError when the command fails."""
        process = await self.start(args)
        stdin, stdout = pipes(process)
        stdin.close()
        errors = asyncio.create_task(tail(process.stderr))
        try:
            async with asyncio.timeout(timeout):
                while True:
                    try:
                        line = await stdout.readline()
                    except ValueError:
                        continue
                    if not line:
                        break
                    yield line
                code = await process.wait()
            if code != 0:
                msg = f"docker {args[0]} failed ({code}): {(await errors).strip()[-500:]}"
                raise SandboxError(msg)
        except TimeoutError:
            msg = f"docker {args[0]} timed out after {timeout:g} s"
            raise SandboxError(msg) from None
        finally:
            await end(process, stdout)
            errors.cancel()


def pipes(
    process: asyncio.subprocess.Process,
) -> tuple[asyncio.StreamWriter, asyncio.StreamReader]:
    """The standard input and output of a process that `DockerCLI.start` made."""
    if process.stdin is None or process.stdout is None:
        msg = "the container must be started with its standard input and output piped"
        raise SandboxError(msg)
    return process.stdin, process.stdout


async def end(process: asyncio.subprocess.Process, *unread: asyncio.StreamReader | None) -> None:
    """Kill `process` if it still runs, and wait until it is gone. `unread` are the streams that
    nobody reads any more: asyncio sees the end of a process only once its pipes are empty, so
    one that printed more than fits would never end."""
    if process.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        for stream in unread:
            while stream is not None and await stream.read(1 << 20):
                pass
        await process.wait()


async def tail(stream: asyncio.StreamReader | None, keep: int = 4000) -> str:
    """Read `stream` to its end and return the last `keep` bytes as text."""
    kept = b""
    while stream is not None and (chunk := await stream.read(65536)):
        kept = (kept + chunk)[-keep:]
    return kept.decode("utf-8", errors="replace")


def host_user() -> str:
    """This process's `uid:gid`, unless it is root."""
    uid, gid = os.getuid(), os.getgid()
    return FALLBACK_USER if uid == 0 else f"{uid}:{gid}"


def mount_path(path: Path, what: str) -> str:
    text = str(path)
    if not path.is_absolute():
        msg = f"{what} must be an absolute path on the Docker host, got {text!r}"
        raise SandboxConfigError(msg)
    if "," in text or "\n" in text:
        msg = f"{what} cannot contain a comma or a newline: {text!r}"
        raise SandboxConfigError(msg)
    return text


@dataclass(frozen=True)
class ContainerConfig:
    """How the containers run. `from_settings` builds it from the gate's `LAWC_HEALER_*`.

    `upstream_ca_file` is for tests only: the proxy then trusts that CA (and no other) for
    `api.anthropic.com`, so a stub model server can stand in for Anthropic.
    """

    runner_image: str
    proxy_image: str
    api_key_file: Path
    model: str
    session_cap_usd: Decimal
    timeout_seconds: float
    egress_network: str = "bridge"
    user: str = field(default_factory=host_user)
    upstream_ca_file: Path | None = None
    name_prefix: str = "lawc-agent"

    def __post_init__(self) -> None:
        mount_path(self.api_key_file, "LAWC_HEALER_API_KEY_FILE")
        if self.upstream_ca_file is not None:
            mount_path(self.upstream_ca_file, "the upstream CA file")
        if self.session_cap_usd <= 0:
            msg = "the session cap must be positive"
            raise SandboxConfigError(msg)

    @classmethod
    def from_settings(cls, settings: GateSettings) -> Self:
        if settings.healer_enabled and not settings.healer_api_key_file:
            msg = (
                "LAWC_HEALER_API_KEY_FILE is not set: the egress proxy needs the path of the "
                "API key's file on the Docker host (docs/repair-agent.md §8)"
            )
            raise SandboxConfigError(msg)
        return cls(
            runner_image=settings.healer_runner_image,
            proxy_image=settings.healer_proxy_image,
            # Switched off, the gate only removes what is left, and that takes no key.
            api_key_file=Path(settings.healer_api_key_file or "/unset"),
            model=settings.healer_model,
            session_cap_usd=settings.healer_session_cap_usd,
            timeout_seconds=float(settings.healer_session_timeout_seconds),
            egress_network=settings.healer_egress_network,
            user=SANDBOX_USER,
        )


@dataclass(frozen=True)
class SessionNames:
    """The Docker objects of one session, all labelled `lawc.healer.session=<key>`."""

    key: str
    proxy: str
    runner: str
    volume: str
    replay: str


class Containers:
    """Starts and removes the containers of one gate, which its label tells from another's."""

    def __init__(self, config: ContainerConfig, *, docker: DockerCLI | None = None) -> None:
        self.config = config
        self.docker = docker or DockerCLI()

    @property
    def lifetime_seconds(self) -> int:
        return int(self.config.timeout_seconds) + LIFETIME_MARGIN

    def names(self, session_key: str) -> SessionNames:
        if not SESSION_KEY.fullmatch(session_key):
            msg = f"invalid session key {session_key[:80]!r}"
            raise ValueError(msg)
        base = f"{self.config.name_prefix}-{session_key}"
        return SessionNames(
            key=session_key,
            proxy=f"{base}-proxy",
            runner=f"{base}-runner",
            volume=f"{base}-egress",
            replay=f"{base}-replay",
        )

    def _labels(self, names: SessionNames) -> list[str]:
        owner = f"{OWNER_LABEL}={self.config.name_prefix}"
        return ["--label", f"{LABEL}={names.key}", "--label", owner]

    def _closed(self, *, memory: str, cpus: str, pids: str) -> list[str]:
        """What every container has: nothing to write to, no rights, and limits. The image must
        be there already: starting a session never downloads one."""
        return [
            "--pull", "never",
            "--read-only",
            "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--pids-limit", pids,
            "--memory", memory,
            "--cpus", cpus,
            "--user", self.config.user,
        ]  # fmt: skip

    def proxy_args(self, names: SessionNames) -> list[str]:
        """`docker run` arguments for the session's egress proxy (detached)."""
        config = self.config
        args = [
            "run",
            "--detach",
            "--name",
            names.proxy,
            *self._labels(names),
            "--network",
            config.egress_network,
            *self._closed(memory="128m", cpus="1", pids="64"),
            *_LOG_LIMITS,
            "--tmpfs",
            "/tmp:rw,size=16m,mode=1777",  # noqa: S108 - a tmpfs inside the container
            "--mount",
            f"type=volume,source={names.volume},target={EGRESS_DIR}",
            "--mount",
            f"type=bind,source={mount_path(config.api_key_file, 'the key file')},"
            f"target={KEY_PATH},readonly",
        ]
        if config.upstream_ca_file is not None:
            args += [
                "--mount",
                f"type=bind,source={mount_path(config.upstream_ca_file, 'the CA file')},"
                f"target={UPSTREAM_CA_PATH},readonly",
                "--env",
                f"SSL_CERT_FILE={UPSTREAM_CA_PATH}",
            ]
        return [
            *args,
            "--entrypoint",
            "timeout",
            config.proxy_image,
            "--kill-after=10",
            str(self.lifetime_seconds),
            "python",
            "/app/proxy.py",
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
        self, names: SessionNames, bundle_dir: Path, command: Sequence[str] = RUNNER_COMMAND
    ) -> list[str]:
        """`docker run` arguments for the runner: no network, read-only, no capabilities.

        `command` replaces the image's command (tests run probes with it).
        """
        return [
            "run",
            "--rm",
            "--interactive",
            "--name",
            names.runner,
            *self._labels(names),
            "--network",
            "none",
            *self._closed(memory="768m", cpus="2", pids="512"),
            # What it prints goes to the worker, never to the disk.
            "--log-driver",
            "none",
            "--tmpfs",
            "/tmp:rw,size=256m,mode=1777",  # noqa: S108 - a tmpfs inside the container
            "--tmpfs",
            "/home/agent:rw,size=64m,mode=1777",
            "--tmpfs",
            "/workspace:rw,size=512m,mode=1777",
            "--init",
            "--env",
            "HOME=/home/agent",
            "--mount",
            f"type=bind,source={mount_path(bundle_dir, 'the bundle directory')},"
            "target=/bundle,readonly",
            "--mount",
            f"type=volume,source={names.volume},target={EGRESS_DIR},readonly",
            self.config.runner_image,
            "timeout",
            "--kill-after=10",
            str(self.lifetime_seconds),
            *command,
        ]

    def replay_args(
        self, names: SessionNames, source_key: str, repo: Path, nonce: str, seconds: float
    ) -> list[str]:
        """`docker run` arguments that parse a source's fixtures with the code in `repo`."""
        if not SOURCE_KEY.fullmatch(source_key) or not NONCE.fullmatch(nonce):
            msg = "a replay needs a source's key and a nonce of 32 hexadecimal digits"
            raise ValueError(msg)
        return [
            "run",
            "--rm",
            "--name",
            names.replay,
            *self._labels(names),
            "--network",
            "none",
            *self._closed(memory="256m", cpus="1", pids="128"),
            "--log-driver",
            "none",
            "--tmpfs",
            "/tmp:rw,size=64m,mode=1777",  # noqa: S108 - a tmpfs inside the container
            "--env",
            "HOME=/tmp",
            "--env",
            "PYTHONPATH=/repo/src",
            "--env",
            "PYTHONDONTWRITEBYTECODE=1",
            "--workdir",
            "/repo",
            "--mount",
            f"type=bind,source={mount_path(repo, 'the code')},target=/repo,readonly",
            "--entrypoint",
            "timeout",
            self.config.runner_image,
            "--kill-after=10",
            str(int(seconds) + LIFETIME_MARGIN),
            REPLAY_PYTHON,
            "-m",
            "lawc.healer.driver",
            "parse-fixtures",
            source_key,
            nonce,
        ]

    async def start_proxy(self, names: SessionNames, *, ready_timeout: float = 30) -> None:
        """Create the session's volume, start its proxy and wait until it listens."""
        await self.docker.run(["volume", "create", *self._labels(names), names.volume])
        await self.docker.run(self.proxy_args(names))
        loop = asyncio.get_running_loop()
        deadline = loop.time() + ready_timeout
        while True:
            logs = await self.docker.run(["logs", names.proxy], check=False)
            if any(
                event.get("event") == "listening"
                for event in map(_json_line, logs.stdout.splitlines())
            ):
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

    async def account(self, names: SessionNames) -> tuple[Decimal | None, dict[str, int] | None]:
        """What the session may have cost, and its calls and tokens, from the proxy's log.

        The cost is the `committed_usd` of the log's last line: the metered spend plus the
        worst case of every request still in flight when the proxy stopped. The proxy logs
        each request as admitted before it forwards it, so this never under-counts. Read it
        after `halt`, so no request can start after it. None (unreadable, or a proxy that
        never logged a line) makes the caller charge the whole reservation.
        """
        committed: Decimal | None = None
        use = dict.fromkeys(
            (
                "calls",
                "input_tokens",
                "output_tokens",
                "cache_read_tokens",
                "cache_write_tokens",
            ),
            0,
        )
        try:
            async for line in self.docker.lines(["logs", names.proxy]):
                event = _json_line(line)
                _count(use, event)
                with contextlib.suppress(KeyError, InvalidOperation, ValueError):
                    value = Decimal(str(event["committed_usd"]))
                    if value.is_finite() and value >= 0:
                        committed = value
        except SandboxError as error:
            log.warning("the cost of a repair session cannot be read: %s", error)
            return None, None
        return committed, use if committed is not None else None

    async def halt(self, names: SessionNames) -> None:
        """Kill the session's containers, keeping the proxy's log. Never raises."""
        with contextlib.suppress(SandboxError):
            await self.docker.run(["kill", names.runner, names.proxy], check=False)

    async def remove(self, names: SessionNames) -> None:
        """Remove the session's containers and volume. Never raises: `leftovers` says whether
        it worked."""
        every = [names.runner, names.proxy, names.replay]
        with contextlib.suppress(SandboxError):
            await self.docker.run(["rm", "--force", *every], check=False)
        with contextlib.suppress(SandboxError):
            await self.docker.run(["volume", "rm", "--force", names.volume], check=False)

    async def leftovers(self) -> set[str]:
        """The keys of this gate's sessions that still have a container or a volume."""
        only = ["--filter", f"label={OWNER_LABEL}={self.config.name_prefix}"]
        shown = ["--format", f'{{{{.Label "{LABEL}"}}}}']
        found: set[str] = set()
        for listing in (["ps", "--all"], ["volume", "ls"]):
            result = await self.docker.run([*listing, *only, *shown])
            found |= set(result.stdout.decode("utf-8", errors="replace").split())
        return {key for key in found if SESSION_KEY.fullmatch(key)}


def _json_line(line: bytes) -> dict[str, Any]:
    try:
        event = json.loads(line)
    except (ValueError, RecursionError):
        return {}
    return event if isinstance(event, dict) else {}


_TOKENS = {
    "input_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "cache_read_tokens": "cache_read_input_tokens",
    "cache_write_tokens": "cache_creation_input_tokens",
}


def _count(use: dict[str, int], event: Mapping[str, Any]) -> None:
    """Add a call to the model that the proxy forwarded, and its tokens. Counting the tokens
    of a prompt is a request too, but not a call: it is free and answers nothing."""
    path = str(event.get("path", "")).partition("?")[0]
    if event.get("event") != "forwarded" or path != "/v1/messages":
        return
    use["calls"] += 1
    usage = event.get("usage")
    for name, theirs in _TOKENS.items():
        value = usage.get(theirs) if isinstance(usage, Mapping) else None
        if isinstance(value, int) and value > 0:
            use[name] += value

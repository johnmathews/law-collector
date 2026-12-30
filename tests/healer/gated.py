"""A real agent gate inside the test's own process, for the tests of sessions and replays.

They then take the way that production takes: the worker's side asks on a unix socket, and the
gate's side runs Docker (or a stand-in for it).
"""

import asyncio
import contextlib
import secrets
import shutil
import sys
import tempfile
from collections.abc import AsyncIterator, Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from lawc.healer.containers import ContainerConfig, Containers, DockerCLI, DockerResult
from lawc.healer.driver import GateReplayer, ParseRun
from lawc.healer.gate import Gate
from lawc.healer.ledger import Ledger
from lawc.healer.sandbox import Sandbox, SandboxConfig


class GateHere:
    """A gate with a folder of its own. `running()` serves it; its count stays between runs."""

    def __init__(
        self,
        containers: Containers,
        *,
        monthly_cap: str = "50",
        enabled: bool = True,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        **options: Any,
    ) -> None:
        # Short: a unix socket's path may have about 100 characters.
        self.folder = Path(tempfile.gettempdir(), f"lawcgate{secrets.token_hex(4)}")
        self.socket = self.folder / "gate.sock"
        self.containers = containers
        self.ledger = Ledger(
            self.folder / "money.json",
            monthly_cap_usd=Decimal(monthly_cap),
            session_cap_usd=containers.config.session_cap_usd,
            clock=clock,
        )
        self.gate = Gate(containers, self.ledger, self.folder, enabled=enabled, **options)

    @contextlib.asynccontextmanager
    async def running(self) -> AsyncIterator[Path]:
        self.folder.mkdir(exist_ok=True)
        stop = asyncio.Event()
        serving = asyncio.create_task(self.gate.serve(self.socket, stop))
        try:
            while not self.socket.exists():
                if serving.done():
                    serving.result()
                await asyncio.sleep(0.01)
            yield self.socket
        finally:
            stop.set()
            await serving

    def remove(self) -> None:
        shutil.rmtree(self.folder, ignore_errors=True)


class GatedSandbox(Sandbox):
    """The worker's `Sandbox`, with a gate of its own for the time of each session."""

    def __init__(self, containers: Containers, *, max_turns: int = 5, **options: Any) -> None:
        self.containers = containers
        self.here = GateHere(containers, **options)
        super().__init__(
            SandboxConfig(
                gate_socket=self.here.socket,
                model=containers.config.model,
                session_cap_usd=containers.config.session_cap_usd,
                max_turns=max_turns,
                timeout_seconds=containers.config.timeout_seconds,
            )
        )

    async def run(self, *args: Any, **kwargs: Any) -> Any:
        try:
            async with self.here.running():
                return await super().run(*args, **kwargs)
        finally:
            self.here.remove()


class ReplayDocker(DockerCLI):
    """Docker with nothing left of others, whose replay container is the Python command that
    `command(args)` gives for the arguments of its `docker run`."""

    def __init__(self, command: Callable[[list[str]], Sequence[str]]) -> None:
        super().__init__()
        self.command = command
        self.calls: list[list[str]] = []

    async def run(
        self, args: Sequence[str], *, timeout: float = 60, check: bool = True
    ) -> DockerResult:
        return DockerResult(0, b"", b"")

    async def start(self, args: Sequence[str]) -> asyncio.subprocess.Process:
        self.calls.append(list(args))
        return await DockerCLI(sys.executable).start(self.command(list(args)))


class GatedReplayer:
    """The worker's `GateReplayer`, with a gate of its own for the time of each replay."""

    def __init__(self, docker: DockerCLI, *, seconds: float = 60, **options: Any) -> None:
        config = ContainerConfig(
            runner_image="runner:test",
            proxy_image="proxy:test",
            api_key_file=Path("/nonexistent/placeholder-key-file"),
            model="claude-opus-5-5",
            session_cap_usd=Decimal(5),
            timeout_seconds=60,
            user="1000:1000",
        )
        self.here = GateHere(Containers(config, docker=docker), replay_seconds=seconds)
        self.options = options

    async def parse(self, source_key: str, repo: Path) -> ParseRun:
        try:
            async with self.here.running() as socket:
                return await GateReplayer(socket, **self.options).parse(source_key, repo)
        finally:
            self.here.remove()

"""The agent gate: what it refuses, what it counts, and what it never leaves behind (ADR-0021).

Most tests use a stand-in for Docker that records every command. The last ones use the real
images and a gate in a process of its own, and kill things: they follow the stack convention
of `test_sandbox.py`, whose fixtures they share.
"""

import asyncio
import contextlib
import gc
import importlib.util
import json
import os
import signal
import stat
import subprocess
import sys
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

import lawc.healer
from lawc.collectors.registry import Registry
from lawc.config import GateSettings
from lawc.healer import wire
from lawc.healer.bundle import MAX_EVIDENCE_FILES, collect_repo
from lawc.healer.containers import (
    ContainerConfig,
    Containers,
    DockerCLI,
    DockerResult,
    SandboxConfigError,
    SandboxError,
)
from lawc.healer.gate import gate_from_settings, read_ask, run_gate
from lawc.healer.ledger import Ledger, LedgerError, MonthSpentError
from lawc.healer.sandbox import (
    GateCall,
    GateRefusedError,
    Sandbox,
    SandboxConfig,
    SessionRequest,
    SessionStatus,
)

HERE = Path(__file__).resolve().parent
NONCE = "0" * 32
KEY = "20261229-abcdef-1-00ff"


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gated = _load("lawc_tests_gate_gated", HERE / "gated.py")
_sandbox = _load("lawc_tests_gate_sandbox", HERE / "test_sandbox.py")
docker_available = _sandbox.docker_available
images = _sandbox.images
key_file = _sandbox.key_file
resources = _sandbox.resources

LISTENING = b'{"event": "listening", "last_line": "stopped", "committed_usd": "0"}\n'
STOPPED = b'"event": "stopped"'
LOGS = LISTENING + b'{"event": "stopped", "committed_usd": "1.25"}\n'
SLEEPS = "import time; time.sleep(60)"


class Recorder(DockerCLI):
    """Docker that keeps a list of what exists, and records every command."""

    def __init__(self, runner: str = SLEEPS, *, logs: bytes = LOGS) -> None:
        super().__init__(sys.executable)
        self.runner, self.logs = runner, logs
        self.calls: list[list[str]] = []
        self.there: dict[str, str] = {}  # a container or volume to its session
        self.stuck = False
        self.down = False
        self.stopped = False  # the proxy writes its last line only when it is asked to stop

    async def run(
        self, args: Sequence[str], *, timeout: float = 60, check: bool = True
    ) -> DockerResult:
        if self.down:
            raise SandboxError("docker ps failed (1): permission denied")
        args = list(args)
        if args[0] == "ps" and "--all" not in args:
            return DockerResult(0, self.running(), b"")
        if args[0] == "ps" or args[:2] == ["volume", "ls"]:
            return DockerResult(0, "\n".join(self.there.values()).encode(), b"")
        self.calls.append(args)
        if args[0] == "stop":
            self.stopped = True
        if args[0] == "run" or args[:2] == ["volume", "create"]:
            self._made(args)
        if args[0] == "rm" and not self.stuck:
            for name in args[2:]:
                self.there.pop(name, None)
        if args[:2] == ["volume", "rm"] and not self.stuck:
            self.there.pop(args[-1], None)
        return DockerResult(0, self._log(args) if args[0] == "logs" else b"true", b"")

    def running(self) -> bytes:
        """The containers that `docker ps` shows after a session's end."""
        return b""

    def _log(self, args: list[str]) -> bytes:
        lines = self.logs.splitlines(keepends=True)
        if not self.stopped:
            lines = [line for line in lines if STOPPED not in line]
        return b"".join(lines[-1:] if "--tail" in args else lines)

    def _made(self, args: list[str]) -> None:
        self.stopped = False
        session = args[args.index("--label") + 1].partition("=")[2]
        name = args[args.index("--name") + 1] if "--name" in args else args[-1]
        self.there[name] = session

    async def start(self, args: Sequence[str]) -> asyncio.subprocess.Process:
        self.calls.append(list(args))
        self._made(list(args))
        return await super().start(["-c", self.runner])

    @property
    def started(self) -> list[list[str]]:
        return [call for call in self.calls if call[0] == "run"]


def containers(docker: DockerCLI, *, timeout: float = 30, cap: str = "5") -> Containers:
    config = ContainerConfig(
        runner_image="runner:test",
        proxy_image="proxy:test",
        api_key_file=Path("/run/secrets/key"),
        model="claude-opus-5-5",
        session_cap_usd=Decimal(cap),
        timeout_seconds=timeout,
        user="10003:10003",
    )
    return Containers(config, docker=docker)


Make = Callable[..., Any]


@pytest.fixture
def make_gate() -> Iterator[Make]:
    made = []

    def make(docker: DockerCLI, *, timeout: float = 30, **options: Any) -> Any:
        made.append(gated.GateHere(containers(docker, timeout=timeout), **options))
        made[-1].folder.mkdir()
        return made[-1]

    yield make
    for here in made:
        here.remove()


def bundle(tmp_path: Path) -> Path:
    folder = tmp_path / "bundle"
    (folder / "repo").mkdir(parents=True, exist_ok=True)
    (folder / "incident.json").write_text("{}")
    (folder / "repo" / "a.py").write_text("a = 1\n")
    return folder


def worker(here: Any, *, timeout: float = 30) -> Sandbox:
    return Sandbox(SandboxConfig(here.socket, "claude-opus-5-5", Decimal(5), 5, timeout))


def session(tmp_path: Path, key: str = KEY) -> SessionRequest:
    return SessionRequest("nl_bwb", bundle(tmp_path), "Fix it.", session_key=key)


async def until(true: Callable[[], object], seconds: float = 20) -> None:
    async with asyncio.timeout(seconds):
        while not true():
            await asyncio.sleep(0.02)


async def say(socket: Path, *messages: tuple[bytes, Any]) -> dict[str, Any]:
    """Send these messages as anybody could who holds the socket, and return the last answer.

    The rest goes out once the gate has accepted the first, as the worker does it. A gate that
    refuses the first hangs up, and sending more then loses the answer that has already come."""
    reader, writer = await asyncio.open_unix_connection(socket)
    answer: dict[str, Any] = {}

    async def send(*some: tuple[bytes, Any]) -> None:
        with contextlib.suppress(ConnectionError):
            for kind, payload in some:
                data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                await wire.send(writer, kind, data)

    try:
        await send(messages[0])
        async with asyncio.timeout(10):
            while (message := await wire.receive(reader)) is not None:
                if message[0] != wire.EVENT:
                    continue
                answer = json.loads(message[1])
                if answer["event"] == "accepted":
                    await send(*messages[1:])
                if answer["event"] in {"refused", "ended"}:
                    break
        return answer
    finally:
        writer.close()


REPAIR = {"ask": "repair", "session_key": KEY}
REPLAY = {"ask": "replay", "session_key": KEY, "source_key": "nl_bwb", "nonce": NONCE}


# --- what it refuses ------------------------------------------------------------------ #


@pytest.mark.parametrize(
    ("kind", "request_", "why"),
    [
        (wire.REQUEST, {"ask": "exec", "session_key": KEY}, "only does repair and replay"),
        (wire.REQUEST, {"ask": ["run", "--privileged"]}, "only does repair and replay"),
        (wire.REQUEST, {"session_key": KEY}, "only does repair and replay"),
        (wire.REQUEST, {**REPAIR, "image": "alpine"}, "nothing else"),
        (wire.REQUEST, {**REPAIR, "network": "host"}, "nothing else"),
        (wire.REQUEST, {**REPAIR, "session_cap_usd": 500}, "nothing else"),
        (wire.REQUEST, {**REPAIR, "source_key": "nl_bwb", "nonce": NONCE}, "nothing else"),
        (wire.REQUEST, {"ask": "repair"}, "nothing else"),
        (wire.REQUEST, {**REPAIR, "session_key": "../../etc"}, "session_key is not valid"),
        (wire.REQUEST, {**REPAIR, "session_key": "--privileged"}, "session_key is not valid"),
        (wire.REQUEST, {**REPAIR, "session_key": "a b"}, "session_key is not valid"),
        (wire.REQUEST, {**REPAIR, "session_key": "a\n"}, "session_key is not valid"),
        (wire.REQUEST, {**REPAIR, "session_key": "a" * 65}, "session_key is not valid"),
        (wire.REQUEST, {**REPAIR, "session_key": 7}, "session_key is not valid"),
        (wire.REQUEST, {**REPLAY, "source_key": "x --rm"}, "source_key is not valid"),
        (wire.REQUEST, {**REPLAY, "nonce": NONCE + "\n"}, "nonce is not valid"),
        (wire.REQUEST, [REPAIR], "not a JSON object"),
        (wire.REQUEST, b"GET /containers/json HTTP/1.1", "not a JSON object"),
        (wire.INPUT, REPAIR, "not a request"),
    ],
)
async def test_any_other_request_is_refused_and_starts_nothing(
    make_gate: Make, kind: bytes, request_: Any, why: str
) -> None:
    docker = Recorder()
    async with make_gate(docker).running() as socket:
        answer = await say(socket, (kind, request_), (wire.FILES_END, b""))
    assert answer["event"] == "refused"
    assert why in answer["why"]
    assert docker.calls == []


async def test_docker_s_own_language_and_a_message_without_end_are_refused(
    make_gate: Make,
) -> None:
    docker = Recorder()
    async with make_gate(docker).running() as socket:
        reader, writer = await asyncio.open_unix_connection(socket)
        writer.write(b"POST /v1.45/containers/create HTTP/1.1\r\nHost: docker\r\n\r\n")
        message = await wire.receive(reader)
        writer.close()
    assert message is not None and "too long" in json.loads(message[1])["why"]
    assert docker.calls == []


async def test_only_a_few_connections_may_be_open(make_gate: Make) -> None:
    async with make_gate(Recorder()).running() as socket:
        silent = [await asyncio.open_unix_connection(socket) for _ in range(16)]
        reader, writer = await asyncio.open_unix_connection(socket)
        assert await asyncio.wait_for(reader.read(), 5) == b""  # closed at once
        writer.close()
        for _, other in silent:
            other.close()

        async def answered() -> bool:
            with contextlib.suppress(ConnectionError):
                return "only does" in (await say(socket, (wire.REQUEST, {"ask": "x"}))).get(
                    "why", ""
                )
            return False

        async with asyncio.timeout(10):
            while not await answered():
                await asyncio.sleep(0.05)


A_LINK = (wire.FILE, {"path": "a", "size": 0, "link": "/"})
A_FILE = (wire.FILE, {"path": "a", "size": 1})


@pytest.mark.parametrize(
    ("files", "why"),
    [
        ([(wire.FILE, {"path": "../out", "size": 0})], "not a path inside"),
        ([(wire.FILE, {"path": "/etc/passwd", "size": 0})], "not a path inside"),
        ([(wire.FILE, {"path": "a/../../b", "size": 0})], "not a path inside"),
        ([(wire.FILE, {"path": "a//b", "size": 0})], "not a path inside"),
        ([(wire.FILE, {"path": "a,readonly=false", "size": 0})], "not a path inside"),
        ([(wire.FILE, {"path": "a\x00", "size": 0})], "not a path inside"),
        ([(wire.FILE, {"path": "", "size": 0})], "not a path inside"),
        ([(wire.FILE, {"path": "/".join("a" * 30), "size": 0})], "not a path inside"),
        ([(wire.FILE, {"path": "a", "size": 0, "link": "/"})], "valid path and size"),
        ([(wire.FILE, {"path": "a", "size": -1})], "valid path and size"),
        ([(wire.FILE, {"path": "a", "size": True})], "valid path and size"),
        ([(wire.FILE, {"path": "a", "size": 10**12})], "larger than"),
        ([A_FILE, (wire.DATA, b"xy")], "size that was announced"),
        ([A_FILE, (wire.DATA, b"x"), A_FILE], "there twice"),
        ([A_FILE, (wire.DATA, b"x"), (wire.FILE, {"path": "a/b", "size": 0})], "there twice"),
        ([(wire.DATA, b"x")], "unexpected message"),
        ([(wire.INPUT, b"x")], "unexpected message"),
    ],
)
async def test_files_that_do_not_belong_in_the_folder_are_refused(
    make_gate: Make, files: list[tuple[bytes, Any]], why: str
) -> None:
    docker = Recorder()
    here = make_gate(docker)
    before = sorted(p.name for p in here.folder.parent.iterdir() if p.name in {"out", "b"})
    async with here.running() as socket:
        answer = await say(socket, (wire.REQUEST, REPAIR), *files, (wire.FILES_END, b""))
        assert answer["event"] == "refused", answer
        assert why in answer["why"]
        assert docker.started == []
        assert list((here.folder / "files").iterdir()) == []
        assert here.ledger.month_usd() == 0
        # And the gate goes on: the next request is not refused as a second one.
        assert "only does" in (await say(socket, (wire.REQUEST, {"ask": "x"})))["why"]
    after = sorted(p.name for p in here.folder.parent.iterdir() if p.name in {"out", "b"})
    assert after == before


@pytest.mark.parametrize("deep", [True, False])
async def test_files_and_folders_have_one_limit_together(tmp_path: Path, deep: bool) -> None:
    """Empty files in many folders took all of the gate's memory within seconds."""
    reader = asyncio.StreamReader()
    for n in range(500):
        path = "/".join([str(n), *(["d"] * 22 if deep else []), "f"])
        header = json.dumps({"path": path, "size": 0}).encode()
        reader.feed_data(b"F" + len(header).to_bytes(4, "big") + header)
    reader.feed_data(b"Z" + bytes(4))
    # 500 files in 500 folders, or in 23 each.
    with pytest.raises(wire.WireError, match="more than 999 files and folders"):
        await wire.receive_files(reader, tmp_path / "in", max_files=999)
    made = sum(len(folders) + len(files) for _, folders, files in os.walk(tmp_path / "in"))
    assert made <= 999


async def test_a_connection_that_does_not_read_is_cut_off(
    make_gate: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What was not sent stays in the gate's memory for as long as the connection is open."""
    monkeypatch.setattr("lawc.healer.gate.ASK_SECONDS", 0.05)
    monkeypatch.setattr("lawc.healer.gate.CLOSE_SECONDS", 0.05, raising=False)
    docker = Recorder("import sys; sys.stdout.write('x' * 3_000_000)")
    here = make_gate(docker, replay_seconds=0.3)
    async with here.running() as socket:
        reader, writer = await asyncio.open_unix_connection(socket)
        reader._transport.pause_reading()  # type: ignore[attr-defined]
        await wire.send_json(writer, wire.REQUEST, REPLAY)
        await wire.send(writer, wire.FILES_END)
        await until(lambda: docker.started)
        await until(lambda: not here.gate._connections)
        await asyncio.sleep(0.05)
        waiting = [
            thing
            for thing in gc.get_objects()
            if type(thing).__name__ == "_SelectorSocketTransport"
            and thing.get_extra_info("sockname") == str(socket)
            and thing.get_write_buffer_size() > 0
        ]
        assert waiting == []
        writer.close()


async def test_the_worker_sends_no_links(make_gate: Make, tmp_path: Path) -> None:
    request = session(tmp_path)
    (request.bundle_dir / "disk").symlink_to("/")
    docker = Recorder()
    here = make_gate(docker)
    async with here.running():
        with pytest.raises(GateRefusedError, match="disk is not a plain file"):
            await worker(here).run(request, _sandbox.FakeTools())
        await until(lambda: not here.gate._working)
    assert docker.started == []


async def test_switched_off_the_gate_starts_nothing(make_gate: Make) -> None:
    docker = Recorder()
    async with make_gate(docker, enabled=False).running() as socket:
        for ask in (REPAIR, REPLAY):
            answer = await say(socket, (wire.REQUEST, ask), (wire.FILES_END, b""))
            assert "switched off" in answer["why"]
    assert docker.calls == []


async def test_a_second_session_is_refused_while_one_runs(make_gate: Make, tmp_path: Path) -> None:
    docker = Recorder()
    here = make_gate(docker)
    async with here.running() as socket:
        first = asyncio.create_task(worker(here).run(session(tmp_path), _sandbox.FakeTools()))
        await until(lambda: len(docker.started) == 2)
        for ask in (REPAIR, REPLAY):
            answer = await say(socket, (wire.REQUEST, ask), (wire.FILES_END, b""))
            assert "another session is running" in answer["why"]
        first.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await first
        # The worker is gone, so the session ends, and the gate is free again.
        await until(lambda: not docker.there)
        await until(lambda: not here.gate._working)
    assert len(docker.started) == 2


async def test_the_gate_is_free_as_soon_as_it_has_refused(make_gate: Make, tmp_path: Path) -> None:
    docker = Recorder()
    here = make_gate(docker)
    async with here.running() as socket:
        reader, writer = await asyncio.open_unix_connection(socket)
        try:
            await wire.send_json(writer, wire.REQUEST, {**REPAIR, "session_key": "refused"})
            await wire.send_json(writer, *A_LINK)
            events = []
            while "refused" not in events:
                message = await asyncio.wait_for(wire.receive(reader), 10)
                assert message is not None
                events.append(json.loads(message[1])["event"])
            # Nothing of it is left, and its caller has not hung up.
            assert (docker.there, here.ledger.held()) == ({}, set())
            assert not list((here.folder / "files").glob("*"))
            async with GateCall.ask(socket, REPAIR, bundle(tmp_path)):
                assert len(docker.started) == 2
        finally:
            writer.close()


async def test_without_docker_the_gate_serves_and_says_why(make_gate: Make) -> None:
    docker = Recorder()
    docker.down = True
    here = make_gate(docker, sweep_seconds=0.05)
    async with here.running() as socket:
        answer = await say(socket, (wire.REQUEST, REPAIR), (wire.FILES_END, b""))
        assert "cannot start containers: docker ps failed (1): permission denied" in answer["why"]
        docker.down = False  # it looks again by itself
        await until(lambda: here.gate._trouble is None)


# --- what it starts -------------------------------------------------------------------- #

CLOSED = (
    "--pull never --read-only --cap-drop ALL --security-opt no-new-privileges "
    "--pids-limit {pids} --memory {memory} --cpus {cpus} --user 10003:10003"
)
LABELS = f"--label lawc.healer.session={KEY} --label lawc.healer.gate=lawc-agent"


def test_the_containers_are_exactly_these() -> None:
    """Every argument, written out: a change to what the gate starts must be made here too."""
    made = containers(Recorder(), timeout=1800)
    names, name = made.names(KEY), f"lawc-agent-{KEY}"
    assert " ".join(made.proxy_args(names)) == (
        f"run --detach --name {name}-proxy {LABELS} --network bridge "
        + CLOSED.format(pids=64, memory="128m", cpus=1)
        + " --log-driver json-file --log-opt max-size=10m --log-opt max-file=3"
        " --tmpfs /tmp:rw,size=16m,mode=1777"
        f" --mount type=volume,source={name}-egress,target=/run/egress"
        " --mount type=bind,source=/run/secrets/key,"
        "target=/run/secrets/anthropic_api_key,readonly"
        " --entrypoint timeout proxy:test --kill-after=10 2100 python /app/proxy.py"
        " --socket /run/egress/proxy.sock --key-file /run/secrets/anthropic_api_key"
        " --model claude-opus-5-5 --session-cap-usd 5"
    )
    assert " ".join(made.runner_args(names, Path("/gate/files/k"))) == (
        f"run --rm --interactive --name {name}-runner {LABELS} --network none "
        + CLOSED.format(pids=512, memory="768m", cpus=2)
        + " --log-driver none --tmpfs /tmp:rw,size=256m,mode=1777"
        " --tmpfs /home/agent:rw,size=64m,mode=1777 --tmpfs /workspace:rw,size=512m,mode=1777"
        " --init --env HOME=/home/agent"
        " --mount type=bind,source=/gate/files/k,target=/bundle,readonly"
        f" --mount type=volume,source={name}-egress,target=/run/egress,readonly"
        " runner:test timeout --kill-after=10 2100 /opt/runner/bin/python -m agent_runner"
    )
    replay = made.replay_args(names, "nl_bwb", Path("/gate/files/k"), NONCE, 600)
    assert " ".join(replay) == (
        f"run --rm --name {name}-replay {LABELS} --network none "
        + CLOSED.format(pids=128, memory="256m", cpus=1)
        + " --log-driver none --tmpfs /tmp:rw,size=64m,mode=1777 --env HOME=/tmp"
        " --env PYTHONPATH=/repo/src --env PYTHONDONTWRITEBYTECODE=1 --workdir /repo"
        " --mount type=bind,source=/gate/files/k,target=/repo,readonly"
        " --entrypoint timeout runner:test --kill-after=10 900 /opt/lawc/bin/python"
        f" -m lawc.healer.driver parse-fixtures nl_bwb {NONCE}"
    )


async def test_the_containers_get_the_files_and_the_gate_keeps_none(
    make_gate: Make, tmp_path: Path
) -> None:
    seen: list[tuple[str, int]] = []

    class Looks(Recorder):
        async def start(self, args: Sequence[str]) -> asyncio.subprocess.Process:
            root = here.folder / "files" / KEY
            seen.extend(
                (str(p.relative_to(root)), stat.S_IMODE(p.stat().st_mode))
                for p in sorted(root.rglob("*"))
            )
            return await super().start(args)

    docker = Looks("print('{}')")
    here = make_gate(docker)
    async with here.running():
        await worker(here).run(session(tmp_path), _sandbox.FakeTools())
    assert seen == [("incident.json", 0o644), ("repo", 0o755), ("repo/a.py", 0o644)]
    assert not list((here.folder / "files").glob("*"))
    assert docker.there == {}


# --- the money ------------------------------------------------------------------------- #


async def test_the_gate_holds_the_month_whatever_the_worker_says(
    make_gate: Make, tmp_path: Path
) -> None:
    """The worker here has no count at all, as one whose database was emptied."""
    docker = Recorder("print('{}')")
    here = make_gate(docker, monthly_cap="11")  # sessions of up to $5 that cost $1.25
    async with here.running():
        costs = []
        with pytest.raises(GateRefusedError, match=r"says \$6.25 .* cap of \$11"):
            for n in range(20):
                result = await worker(here).run(session(tmp_path, f"s{n}"), _sandbox.FakeTools())
                costs.append(result.spent_usd)
    assert costs == [Decimal("1.25")] * 5
    assert here.ledger.month_usd() == Decimal("6.25")


@pytest.mark.parametrize("again", ["repair", "replay", "replay with bad files"])
async def test_asking_again_does_not_clear_what_a_session_holds(
    make_gate: Make, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, again: str
) -> None:
    """A session's cost could not be written down, so its hold stands in for it. A request with
    the same key must not settle that hold: nothing ran for it, so it would count as $0."""
    docker = Recorder("print('{}')")
    here = make_gate(docker, sweep_seconds=3600)
    settle = here.ledger.settle

    def disk_full(*_: Any) -> None:
        raise LedgerError("no space left on device")

    async with here.running() as socket:
        monkeypatch.setattr(here.ledger, "settle", disk_full)
        await worker(here).run(session(tmp_path), _sandbox.FakeTools())
        assert here.ledger.month_usd() == 5
        monkeypatch.setattr(here.ledger, "settle", settle)
        # Until a sweep has put the count right, nothing starts.
        answer = await say(socket, (wire.REQUEST, REPAIR), (wire.FILES_END, b""))
        assert "no space left" in answer["why"]
        here.gate._trouble = None  # as if that did not stop it
        bad = [(wire.FILE, {"path": "..", "size": 0})] if "bad" in again else []
        await say(
            socket,
            (wire.REQUEST, REPAIR if again == "repair" else REPLAY),
            *bad,
            (wire.FILES_END, b""),
        )
        assert here.ledger.month_usd() == 5
        await here.gate.sweep()
        assert (here.ledger.month_usd(), here.ledger.held()) == (5, set())


async def test_the_money_is_set_aside_on_the_disk_before_the_first_container(
    make_gate: Make, tmp_path: Path
) -> None:
    held: list[Decimal] = []

    class Looks(Recorder):
        async def run(self, args: Sequence[str], **options: Any) -> DockerResult:
            if args[0] == "run":
                held.append(here.ledger.month_usd())
            return await super().run(args, **options)

    here = make_gate(Looks("print('{}')"))
    async with here.running():
        await worker(here).run(session(tmp_path), _sandbox.FakeTools())
    assert held == [Decimal(5)]
    assert here.ledger.month_usd() == Decimal("1.25")


def spent(usd: str, event: str = "stopped") -> bytes:
    return json.dumps({"event": event, "committed_usd": usd}).encode() + b"\n"


@pytest.mark.parametrize("when", ["at the end", "in a sweep"])
@pytest.mark.parametrize(
    "log",
    [
        spent("0.01", "forwarded"),  # the disk was full, and the lines after this one are lost
        spent("0.01") + spent("0.02", "admitted"),
        spent("0.01") + b'{"event": "stop',
        spent("NaN"),
        spent("-1"),
        b'{"event": "stopped"}\n',
        b"",
    ],
)
async def test_without_the_last_line_of_the_proxy_the_whole_hold_counts(
    make_gate: Make, tmp_path: Path, log: bytes, when: str
) -> None:
    """Docker drops lines when the disk is full, and `docker logs` does not say so."""
    docker = Recorder("print('{}')", logs=LISTENING + log)
    here = make_gate(docker, sweep_seconds=3600)
    if when == "in a sweep":
        names = here.containers.names(KEY)
        docker.there = {names.proxy: KEY, names.volume: KEY}
        here.ledger.hold(KEY)
    async with here.running():
        if when == "at the end":
            result = await worker(here).run(session(tmp_path), _sandbox.FakeTools())
            assert (result.spent_usd, result.use) == (None, None)  # the worker counts $5 too
        assert (here.ledger.month_usd(), here.ledger.held()) == (5, set())
    assert docker.there == {}


@pytest.mark.parametrize("when", ["at the end", "in a sweep"])
@pytest.mark.parametrize("how", ["kill hangs", "stop hangs", "it still runs", "ps hangs"])
async def test_a_container_that_may_still_run_costs_the_whole_hold(
    make_gate: Make, tmp_path: Path, how: str, when: str
) -> None:
    class Hangs(Recorder):
        async def run(self, args: Sequence[str], **options: Any) -> DockerResult:
            if f"{args[0]} hangs" == how and "--all" not in args:
                raise SandboxError(f"docker {args[0]} timed out after 15 s")
            return await super().run(args, **options)

        def running(self) -> bytes:
            return b"4fe1\n" if how in {"kill hangs", "it still runs"} else b""

    docker = Hangs("print('{}')")
    here = make_gate(docker, sweep_seconds=3600)
    if when == "in a sweep":
        names = here.containers.names(KEY)
        docker.there = {names.proxy: KEY, names.runner: KEY, names.volume: KEY}
        here.ledger.hold(KEY)
    async with here.running():
        if when == "at the end":
            result = await worker(here).run(session(tmp_path), _sandbox.FakeTools())
            assert result.spent_usd is None
        assert (here.ledger.month_usd(), here.ledger.held()) == (5, set())
    if how == "kill hangs":  # and the proxy is asked to stop all the same
        assert "stop" in [call[0] for call in docker.calls]


async def test_the_runner_ends_then_the_proxy_and_only_then_the_money_is_counted(
    make_gate: Make, tmp_path: Path
) -> None:
    docker = Recorder("print('{}')")
    here = make_gate(docker)
    async with here.running():
        await worker(here).run(session(tmp_path), _sandbox.FakeTools())
    names = here.containers.names(KEY)
    ends = [call for call in docker.calls if call[0] in {"kill", "stop", "logs", "rm"}][-4:]
    assert [(call[0], call[-1]) for call in ends] == [
        ("kill", names.runner),
        ("stop", names.proxy),
        ("logs", names.proxy),
        ("rm", names.replay),
    ]
    assert here.ledger.month_usd() == Decimal("1.25")


async def test_a_gate_that_stops_while_it_counts_finishes_the_count(
    make_gate: Make, tmp_path: Path
) -> None:
    ending, go_on = asyncio.Event(), asyncio.Event()

    class Slow(Recorder):
        async def run(self, args: Sequence[str], **options: Any) -> DockerResult:
            if args[0] in {"kill", "stop"}:
                ending.set()
                await go_on.wait()
            return await super().run(args, **options)

    docker = Slow("print('{}')")
    here = make_gate(docker)
    async with here.running():
        running = asyncio.create_task(worker(here).run(session(tmp_path), _sandbox.FakeTools()))
        await ending.wait()
        asyncio.get_running_loop().call_later(0.3, go_on.set)  # the gate is told to stop first
    assert (here.ledger.month_usd(), here.ledger.held()) == (Decimal("1.25"), set())
    assert docker.there == {}
    await running


async def test_a_proxy_that_cannot_say_what_it_cost_starts_no_session(
    make_gate: Make, tmp_path: Path
) -> None:
    """An image older than the gate: every session would count as $5."""
    docker = Recorder(logs=b'{"event": "listening", "committed_usd": "0"}\n')
    here = make_gate(docker)
    async with here.running():
        with pytest.raises(GateRefusedError, match=r"proxy:test.* older than the agent gate"):
            await worker(here).run(session(tmp_path), _sandbox.FakeTools())
    assert here.ledger.month_usd() == 0 and here.ledger.held() == set() and docker.there == {}
    assert len(docker.started) == 1  # the proxy only


async def test_an_end_before_the_start_is_a_refusal(tmp_path: Path, make_gate: Make) -> None:
    """Whatever a gate says instead of "started": no runner ran."""
    here = make_gate(Recorder())

    async def odd(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        for event in ("accepted", "ended"):
            await wire.send_json(writer, wire.EVENT, {"event": event, "error": "no proxy"})
        await reader.read()
        writer.close()

    async with await asyncio.start_unix_server(odd, here.socket):
        with pytest.raises(GateRefusedError, match="did not start it"):
            async with asyncio.timeout(10):
                await worker(here).run(session(tmp_path), _sandbox.FakeTools())


async def test_a_refusal_after_the_start_is_not_free(tmp_path: Path, make_gate: Make) -> None:
    """The worker counts $0 only when nothing started."""
    here = make_gate(Recorder())

    async def odd(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        for event in ("accepted", "started", "refused"):
            await wire.send_json(writer, wire.EVENT, {"event": event, "why": "no"})
        await reader.read()
        writer.close()

    async with await asyncio.start_unix_server(odd, here.socket):
        result = await worker(here).run(session(tmp_path), _sandbox.FakeTools())
    assert result.status is SessionStatus.FAILED and result.spent_usd is None


async def test_a_runner_that_docker_cannot_start_is_a_session_and_is_counted(
    make_gate: Make, tmp_path: Path
) -> None:
    """The worker was told that it started, so this is no refusal: the proxy says what it cost."""

    class NoRunner(Recorder):
        async def start(self, args: Sequence[str]) -> asyncio.subprocess.Process:
            raise SandboxError("docker run could not start: too many open files")

    here = make_gate(NoRunner())
    async with here.running():
        result = await worker(here).run(session(tmp_path), _sandbox.FakeTools())
    assert result.status is SessionStatus.FAILED and "too many open files" in result.detail
    assert result.spent_usd is not None and result.spent_usd > 0
    assert result.spent_usd == here.ledger.month_usd()


async def test_as_many_files_as_a_bundle_needs_and_no_more(make_gate: Make) -> None:
    """Thousands of files get the gate killed for its memory on a server without swap."""
    docker = Recorder("print('{}')")
    here = make_gate(docker)
    async with here.running() as socket:
        for count, what in ((2000, "ended"), (2001, "refused")):
            files = [(wire.FILE, {"path": f"f{n}", "size": 0}) for n in range(count)]
            answer = await say(socket, (wire.REQUEST, REPAIR), *files, (wire.FILES_END, b""))
            assert answer["event"] == what, answer
        assert answer["why"] == "more than 2000 files and folders"
    assert len(docker.started) == 2  # one session's proxy and runner


def test_a_real_bundle_is_far_below_the_gate_s_limit() -> None:
    package = Path(lawc.healer.__file__).parents[1]
    for source in Registry.discover():
        files, _ = collect_repo(package, source)
        folders = {folder for file in files for folder in Path(file).parents}
        # Beside the code: the evidence, twice at most, and a few files that describe it.
        most = len(files) + len(folders) + 2 * MAX_EVIDENCE_FILES + 10
        assert most < wire.MAX_FILES / 4, source.key


async def test_a_count_that_cannot_be_read_starts_no_session(
    make_gate: Make, tmp_path: Path
) -> None:
    docker = Recorder()
    here = make_gate(docker)
    here.ledger.path.write_text('{"spent": {"2026-12": "-40"}, "held": {}}')
    async with here.running():
        with pytest.raises(GateRefusedError, match="cannot read its count"):
            await worker(here).run(session(tmp_path), _sandbox.FakeTools())
    assert docker.started == []


@pytest.mark.parametrize(
    "text",
    [
        "", "[]", "{}", "null", '{"spent": [], "held": {}}',
        '{"spent": {"2026-12": 3}, "held": {}}', '{"spent": {"2026-12": "NaN"}, "held": {}}',
        '{"spent": {"2026-12": "x"}, "held": {}}', '{"spent": {}, "held": {"k": {"usd": "5"}}}',
    ],
)  # fmt: skip
def test_a_broken_count_is_an_error_and_never_zero(tmp_path: Path, text: str) -> None:
    ledger = Ledger(
        tmp_path / "money.json", monthly_cap_usd=Decimal(50), session_cap_usd=Decimal(5)
    )
    ledger.path.write_text(text)
    for use in (ledger.month_usd, ledger.check, ledger.held, lambda: ledger.hold("k")):
        with pytest.raises(LedgerError):
            use()
    assert ledger.path.read_text() == text


def test_the_count_by_month(tmp_path: Path) -> None:
    now = [datetime(2026, 12, 31, 23, 59, tzinfo=UTC)]

    def ledger() -> Ledger:  # a new one each time, as after a restart
        return Ledger(
            tmp_path / "money.json",
            monthly_cap_usd=Decimal(10),
            session_cap_usd=Decimal(5),
            clock=lambda: now[0],
        )

    assert ledger().month_usd() == 0
    ledger().hold("a")
    with pytest.raises(LedgerError, match="counted already"):
        ledger().hold("a")
    ledger().hold("b")
    with pytest.raises(MonthSpentError, match=r"\$10 for this month"):
        ledger().hold("c")
    ledger().settle("a", Decimal("0.10"))
    ledger().settle("a", Decimal("9"))  # it is settled, and stays so
    assert ledger().month_usd() == Decimal("5.10")
    now[0] = datetime(2027, 1, 1, 0, 1, tzinfo=UTC)
    assert ledger().month_usd() == 0
    ledger().settle("b", None)  # not known: the whole cap, in the month it began
    assert ledger().month_usd() == 0
    now[0] = datetime(2026, 12, 31, 23, 59, tzinfo=UTC)
    assert ledger().month_usd() == Decimal("5.10")
    assert ledger().held() == set()


def test_a_count_that_cannot_be_written_is_an_error(tmp_path: Path) -> None:
    ledger = Ledger(
        tmp_path / "gone" / "money.json", monthly_cap_usd=Decimal(50), session_cap_usd=Decimal(5)
    )
    with pytest.raises(LedgerError, match="cannot write"):
        ledger.hold("k")


# --- nothing is left -------------------------------------------------------------------- #


async def test_a_session_past_its_time_is_ended_counted_and_removed(
    make_gate: Make, tmp_path: Path
) -> None:
    docker = Recorder()
    here = make_gate(docker, timeout=0.5)
    async with here.running():
        result = await worker(here).run(session(tmp_path), _sandbox.FakeTools())
    assert result.status is SessionStatus.TIMEOUT
    assert result.spent_usd == Decimal("1.25") == here.ledger.month_usd()
    assert docker.there == {}


async def test_the_time_limit_holds_for_a_worker_that_does_not_read(
    make_gate: Make, tmp_path: Path
) -> None:
    docker = Recorder("while True: print('x' * 10000)")
    here = make_gate(docker, timeout=0.5)
    async with here.running() as socket:
        reader, writer = await asyncio.open_unix_connection(socket)
        await wire.send_json(writer, wire.REQUEST, REPAIR)
        await wire.send(writer, wire.FILES_END)
        await until(lambda: len(docker.started) == 2)
        await until(lambda: not docker.there)
        writer.close()
        del reader


async def test_a_gate_that_stops_ends_the_session_first(make_gate: Make, tmp_path: Path) -> None:
    docker = Recorder()
    here = make_gate(docker)
    async with here.running():
        running = asyncio.create_task(worker(here).run(session(tmp_path), _sandbox.FakeTools()))
        await until(lambda: len(docker.started) == 2)
    assert docker.there == {}
    assert here.ledger.month_usd() == Decimal("1.25")
    result = await running
    assert result.status is SessionStatus.FAILED and "went away" in result.detail
    assert result.spent_usd is None  # the worker does not know, and charges the whole cap


@pytest.mark.parametrize("which", ["proxy", "runner"])
async def test_a_gate_that_stops_while_a_container_starts_leaves_none(
    make_gate: Make, tmp_path: Path, which: str
) -> None:
    """Docker goes on making a container when the command that asked for it is killed. One that
    is not there yet cannot be removed, so the gate waits until it is."""
    starting = asyncio.Event()

    class Slow(Recorder):
        made_at = 0.0

        async def run(self, args: Sequence[str], **options: Any) -> DockerResult:
            loop = asyncio.get_running_loop()
            if which == "proxy" and args[0] == "run":
                starting.set()
                loop.call_later(0.4, self._made, list(args))
                await asyncio.sleep(0.5)
                return DockerResult(0, b"", b"")
            if args[0] == "inspect" and args[-1] not in self.there:
                return DockerResult(1, b"", b"No such object")
            return await super().run(args, **options)

        async def start(self, args: Sequence[str]) -> asyncio.subprocess.Process:
            process = await DockerCLI.start(self, ["-c", self.runner])
            asyncio.get_running_loop().call_later(0.4, self._made, list(args))
            starting.set()
            return process

    docker = Slow()
    here = make_gate(docker)
    async with here.running():
        running = asyncio.create_task(worker(here).run(session(tmp_path), _sandbox.FakeTools()))
        await starting.wait()
    await asyncio.sleep(0.6)
    assert docker.there == {}
    with contextlib.suppress(GateRefusedError):
        await running


async def test_what_an_earlier_gate_left_is_counted_and_removed_first(make_gate: Make) -> None:
    docker = Recorder()
    here = make_gate(docker)
    names = here.containers.names("lost")
    docker.there = {names.proxy: "lost", names.runner: "lost", names.volume: "lost", "z": "--x"}
    here.ledger.hold("lost")
    here.ledger.hold("gone")  # a session of which not even a container is left
    (here.folder / "files" / "lost").mkdir(parents=True)
    async with here.running():
        assert docker.there == {"z": "--x"}  # not a name of ours: never given to Docker
        assert here.ledger.month_usd() == Decimal("6.25")
        assert not (here.folder / "files").exists()
    assert not [call for call in docker.calls if "--x" in call]


async def test_a_container_that_stays_stops_new_sessions_until_it_is_gone(
    make_gate: Make, tmp_path: Path
) -> None:
    docker = Recorder("print('{}')")
    here = make_gate(docker, sweep_seconds=0.2)
    async with here.running():
        docker.stuck = True
        await worker(here).run(session(tmp_path), _sandbox.FakeTools())
        with pytest.raises(GateRefusedError, match="cannot"):
            await worker(here).run(session(tmp_path, "next"), _sandbox.FakeTools())
        docker.stuck = False
        await until(lambda: here.gate._trouble is None)
        assert docker.there == {}


async def test_a_container_that_comes_after_the_first_look_is_removed_too(
    make_gate: Make,
) -> None:
    """Docker may still be making one when the gate is killed, and finish it later."""
    docker = Recorder()
    here = make_gate(docker, sweep_seconds=0.2)
    here.ledger.hold(KEY)
    async with here.running():
        assert here.ledger.month_usd() == 5 and docker.there == {}
        await docker.run(here.containers.proxy_args(here.containers.names(KEY)))
        assert docker.there != {}
        await until(lambda: docker.there == {})
        assert here.ledger.month_usd() == 5  # counted once


# --- the process -------------------------------------------------------------------------- #


def test_the_gate_has_no_database_or_http_client_in_it() -> None:
    code = "import sys, lawc.healer.gate; print(' '.join(sys.modules))"
    env = {**os.environ, "COVERAGE_PROCESS_START": ""}
    loaded = subprocess.run(  # noqa: S603 - this Python, a fixed program
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, env=env
    ).stdout.split()
    heavy = {"sqlalchemy", "psycopg", "httpx2", "fastapi", "procrastinate", "lawc.collectors"}
    assert heavy.isdisjoint(loaded)
    assert not [name for name in loaded if name.startswith(("lawc.db", "lawc.fetch", "lawc.api"))]


def settings(folder: Path, **values: Any) -> GateSettings:
    return GateSettings(
        _env_file=None,
        **{
            "healer_gate_dir": str(folder),
            "healer_gate_socket": str(folder / "gate.sock"),
            "healer_enabled": True,
            "healer_api_key_file": "/run/key",
            **values,
        },
    )


def test_the_gate_s_settings_have_no_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAWC_DATABASE_URL", "postgresql://lawc:secret@db/lawc")
    assert "secret" not in repr(GateSettings(_env_file=None))
    # What it reads is the repair agent's and its log level: a new one is a decision.
    assert all(f == "log_level" or f.startswith("healer_") for f in GateSettings.model_fields)


def test_the_gate_needs_a_folder_and_a_key_file(tmp_path: Path) -> None:
    for folder in ("", "relative", str(tmp_path / "missing")):
        with pytest.raises(SandboxConfigError, match="LAWC_HEALER_GATE_DIR"):
            gate_from_settings(settings(tmp_path, healer_gate_dir=folder))
    with pytest.raises(SandboxConfigError, match="LAWC_HEALER_API_KEY_FILE"):
        gate_from_settings(settings(tmp_path, healer_api_key_file=""))
    made = gate_from_settings(settings(tmp_path, healer_session_cap_usd=4))
    assert made.containers.config.session_cap_usd == made.ledger.session_cap_usd == 4


async def test_the_process_serves_its_group_only_and_one_folder_has_one_gate(
    make_gate: Make, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def nothing(self: Containers) -> set[str]:
        return set()

    monkeypatch.setattr(Containers, "leftovers", nothing)
    here = make_gate(Recorder())
    serving = asyncio.create_task(run_gate(settings(here.folder)))
    await until(here.socket.exists)
    assert stat.S_IMODE(here.socket.stat().st_mode) == 0o660  # from its first moment
    (here.folder / "other").mkdir()  # and nothing else is made with those rights
    assert stat.S_IMODE((here.folder / "other").stat().st_mode) & 0o700 == 0o700
    with pytest.raises(SandboxConfigError, match="another agent gate"):
        await run_gate(settings(here.folder, healer_gate_socket=str(here.folder / "b.sock")))
    # A look, as the health check does, is no request.
    _, writer = await asyncio.open_unix_connection(here.socket)
    writer.close()
    os.kill(os.getpid(), signal.SIGTERM)
    await asyncio.wait_for(serving, 10)
    assert not here.socket.exists()


def test_a_request_is_read_strictly() -> None:
    ask = read_ask((wire.REQUEST, json.dumps(REPLAY).encode()))
    assert (ask.what, ask.key, ask.source_key, ask.nonce) == ("replay", KEY, "nl_bwb", NONCE)


# --- with real containers, and things that are killed ------------------------------------ #


@contextlib.asynccontextmanager
async def gate_process(folder: Path, *args: str) -> AsyncIterator[asyncio.subprocess.Process]:
    process = await asyncio.create_subprocess_exec(
        sys.executable, str(HERE / "gate_process.py"), str(folder), *args
    )
    try:
        await until(lambda: (folder / "gate.sock").exists())
        yield process
    finally:
        if process.returncode is None:
            process.terminate()
        await asyncio.wait_for(process.wait(), 60)


async def left(prefix: str) -> list[str]:
    only = ["--filter", f"label=lawc.healer.gate={prefix}"]
    running = await _sandbox.adocker("ps", *only, "--format", "{{.Names}}")
    volumes = await _sandbox.adocker("volume", "ls", *only, "--format", "{{.Name}}")
    return sorted(name.rpartition("-")[2] for name in (running + volumes).decode().split())


async def gone(prefix: str, seconds: float = 30) -> None:
    async with asyncio.timeout(seconds):
        while await left(prefix):
            await asyncio.sleep(0.2)


async def test_no_container_is_left_when_the_worker_or_the_gate_is_killed(
    images: tuple[str, str], resources: Any, key_file: Path, make_gate: Make, tmp_path: Path
) -> None:
    here = make_gate(Recorder())
    (here.folder / "gate.sock").unlink(missing_ok=True)
    prefix = resources.token
    args = (*images, str(key_file), prefix)
    ask = {"ask": "repair", "session_key": "killed"}
    for name in ("proxy", "runner"):
        resources.containers.append(f"{prefix}-killed-{name}")
    resources.volumes.append(f"{prefix}-killed-egress")

    async with gate_process(here.folder, *args) as gate:
        # The worker is killed: its connection is gone.
        async with GateCall.ask(here.socket, ask, bundle(tmp_path)):
            async with asyncio.timeout(30):
                while await left(prefix) != ["egress", "proxy", "runner"]:
                    await asyncio.sleep(0.1)
        await gone(prefix)
        await until(lambda: not here.ledger.held())
        assert here.ledger.month_usd() == 0  # it asked the model nothing

        # A look at whether the gate is free: a request that it refuses for its own sake.
        # No answer at all would say nothing about that, so it fails here.
        while "another" in (await say(here.socket, (wire.REQUEST, ask), A_LINK))["why"]:
            await asyncio.sleep(0.1)

        # The gate is killed: nobody is left to clean up.
        async with GateCall.ask(here.socket, ask, bundle(tmp_path)) as call:
            async with asyncio.timeout(30):
                while "runner" not in await left(prefix):
                    await asyncio.sleep(0.1)
            gate.kill()
            await gate.wait()
            await call.finish()
            assert call.ended is None
    assert "proxy" in await left(prefix)
    assert here.ledger.month_usd() == 5  # what it held counts until somebody knows better

    # Docker starts the gate again, and that one cleans up before it listens.
    (here.folder / "gate.sock").unlink()
    async with gate_process(here.folder, *args):
        assert await left(prefix) == []
        assert here.ledger.month_usd() == 0


async def test_the_containers_end_by_themselves_when_no_gate_comes_back(
    images: tuple[str, str],
    resources: Any,
    key_file: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("lawc.healer.containers.LIFETIME_MARGIN", 0)
    network = await asyncio.to_thread(resources.network)
    made = _sandbox.sandbox_for(images, resources, key_file, network=network, timeout=4).containers
    names = made.names("alone")
    _sandbox.track(resources, names)
    await made.start_proxy(names)
    process = await made.docker.start(made.runner_args(names, tmp_path, ("sleep", "600")))
    async with asyncio.timeout(30):
        while "runner" not in await left(resources.token):
            await asyncio.sleep(0.1)
    async with asyncio.timeout(30):
        while await left(resources.token) != ["egress"]:
            await asyncio.sleep(0.2)
    assert await process.wait() == 124  # `timeout` ended it

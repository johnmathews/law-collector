"""The guard that keeps every test on this machine (`tests/guard/network_guard.py`), and the fixed
time at which a worker in a test reads its schedules."""

import socket
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import httpx2
import procrastinate.periodic
import pytest

from lawc.collectors.registry import Registry
from lawc.runs.jobs import SCHEDULED_TASK, create_app

OUTSIDE = "192.0.2.1"  # an address for documentation: no machine has it


def _udp(send: Callable[[socket.socket], object]) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        send(sock)


@pytest.mark.parametrize(
    "reach",
    [
        pytest.param(lambda: _udp(lambda s: s.connect((OUTSIDE, 53))), id="connect"),
        pytest.param(lambda: socket.create_connection(("portal.test", 443), 1), id="a name"),
        pytest.param(lambda: _udp(lambda s: s.connect_ex((OUTSIDE, 53))), id="connect_ex"),
        pytest.param(lambda: _udp(lambda s: s.sendto(b"x", (OUTSIDE, 53))), id="sendto"),
        pytest.param(lambda: _udp(lambda s: s.sendmsg([b"x"], [], 0, (OUTSIDE, 53))), id="sendmsg"),
        pytest.param(lambda: socket.gethostbyname("portal.test"), id="gethostbyname"),
        pytest.param(lambda: socket.gethostbyaddr(OUTSIDE), id="gethostbyaddr"),
        pytest.param(lambda: socket.getnameinfo((OUTSIDE, 443), 0), id="getnameinfo"),
        pytest.param(lambda: httpx2.get("https://portal.test/a"), id="httpx2"),
    ],
)
def test_another_machine_is_refused_by_name(
    reach: Callable[[], object], network_refusals: Path
) -> None:
    with pytest.raises(AssertionError, match=r"tried to reach (192\.0\.2\.1|portal\.test) "):
        reach()
    assert network_refusals.read_text(encoding="utf-8").count("\n") == 1
    network_refusals.write_text("", encoding="utf-8")


async def test_the_event_loop_is_refused_too(network_refusals: Path) -> None:
    async with httpx2.AsyncClient() as client:
        for host in (OUTSIDE, "portal.test"):
            with pytest.raises((AssertionError, ExceptionGroup)):  # anyio groups it
                await client.get(f"https://{host}/a")
            assert f"tried to reach {host} " in network_refusals.read_text(encoding="utf-8")
    network_refusals.write_text("", encoding="utf-8")


def test_this_machine_is_reached() -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:
        for host in ("127.0.0.1", "localhost"):
            with socket.create_connection((host, server.getsockname()[1]), 5) as sock:
                assert sock.getpeername()[0] == "127.0.0.1"
    socket.getfqdn()  # our own name, as Python's HTTP server asks for it


def test_a_python_that_a_test_starts_is_refused_too(network_refusals: Path) -> None:
    code = f"import socket; socket.create_connection(({OUTSIDE!r}, 443), 1)"
    done = subprocess.run(  # noqa: S603 - this Python, a fixed program
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )
    assert f"NetworkRefusedError: a test tried to reach {OUTSIDE}" in done.stderr
    assert OUTSIDE in network_refusals.read_text(encoding="utf-8")  # so its test would fail
    network_refusals.write_text("", encoding="utf-8")


def test_no_source_is_due_when_a_worker_in_a_test_starts() -> None:
    """With every source of the product: a new one that is due then needs another time in
    `tests/conftest.py`."""
    registry = Registry.discover()
    assert registry.enabled()
    app = create_app(conninfo="postgresql://unused/x", registry=registry, environment=None)
    deferrer = procrastinate.periodic.PeriodicDeferrer(app.periodic_registry)
    now = vars(procrastinate.periodic)["time"].time()
    assert SCHEDULED_TASK not in [job.task.name for job, _ in deferrer.get_previous_tasks(at=now)]

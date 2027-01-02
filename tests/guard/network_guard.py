"""No test reaches another machine: each connection and name lookup outside this one is refused.

An audit hook sees them all, whatever library makes them, and nothing can take it away again.
`tests/conftest.py` loads it in each pytest process, and `sitecustomize.py` beside this file in
each Python that a test starts with our environment. Each refusal is also written to the file that
`REFUSALS` names, because code under test may catch the error and go on: a run counts it as one
more failed download. `tests/conftest.py` fails the test that wrote there.

It does not see a program that is not Python, a container, a Python started with `-I`, `-E` or an
environment of its own, or Postgres's C library, which connects to the local stack.
"""

import os
import socket
import sys
from ipaddress import ip_address
from typing import Any

REFUSALS = "TESTS_NETWORK_REFUSALS"
_TO_AN_ADDRESS = {"socket.connect", "socket.sendto", "socket.sendmsg"}
_LOOKUPS = {"socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"}
_OUR_NAMES = {"", "localhost", socket.gethostname()}  # Python's HTTP server looks up its own name


class NetworkRefusedError(AssertionError):
    """A test tried to reach another machine."""


def _is_here(host: str) -> bool:
    if host in _OUR_NAMES:
        return True
    try:
        address = ip_address(host.partition("%")[0])
    except ValueError:
        return False
    return address.is_loopback or address.is_unspecified


def _is_address(host: str) -> bool:
    try:
        ip_address(host.partition("%")[0])
    except ValueError:
        return False
    return True


def _guard(event: str, args: tuple[Any, ...]) -> None:
    if not event.startswith("socket."):
        return
    if event in _TO_AN_ADDRESS:
        sock, address = args
        if sock.family not in (socket.AF_INET, socket.AF_INET6) or not address:
            return
        host = address[0]
    elif event in _LOOKUPS:
        host = args[0]
    elif event == "socket.getnameinfo":
        host = args[0][0]
    else:
        return
    name = host.decode("ascii", "replace") if isinstance(host, bytes | bytearray) else host or ""
    # Python asks for the "address" of an address too, and no name server hears of that.
    if _is_here(name) or (event == "socket.getaddrinfo" and _is_address(name)):
        return
    msg = f"a test tried to reach {name} ({event}): tests reach this machine alone"
    if path := os.environ.get(REFUSALS):
        with open(path, "a", encoding="utf-8") as file:
            file.write(msg + "\n")
    raise NetworkRefusedError(msg)


sys.addaudithook(_guard)

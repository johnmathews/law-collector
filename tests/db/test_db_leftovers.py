"""A test run that was killed leaves its databases behind; the next run drops them."""

import os
import subprocess
import sys
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg import sql

from lawc.config import Settings

NOW = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)
OLD = NOW - timedelta(hours=3)
LATER = timedelta(hours=3)

IsLeftover = Callable[..., bool]
DropLeftovers = Callable[..., list[str]]


@pytest.fixture(scope="module")
def ended_pid() -> int:
    """The id of a process that has ended."""
    process = subprocess.Popen([sys.executable, "-c", ""])
    process.wait()
    return process.pid


@pytest.fixture
def server(postgres_available: None) -> Iterator[psycopg.Connection]:
    url = Settings(_env_file=None).database_url.replace("postgresql+psycopg://", "postgresql://")
    with psycopg.connect(url, autocommit=True) as conn:
        yield conn


@pytest.fixture
def make_database(server: psycopg.Connection) -> Iterator[Callable[[str], str]]:
    made: list[str] = []

    def make(name: str) -> str:
        server.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        made.append(name)
        return name

    yield make
    for name in made:
        server.execute(
            sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name))
        )


def _exists(server: psycopg.Connection, name: str) -> bool:
    row = server.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone()
    return row is not None


@pytest.mark.parametrize("suffix", ["", "_tpl", "_9bc8ff9b", "_9bc8ff9b_empty"])
def test_an_old_database_of_an_ended_process_is_a_leftover(
    is_leftover_database: IsLeftover, ended_pid: int, suffix: str
) -> None:
    assert is_leftover_database(f"lawc_test_{ended_pid}_0123abcd{suffix}", OLD, now=NOW)


def test_a_database_of_a_running_process_is_kept(is_leftover_database: IsLeftover) -> None:
    assert not is_leftover_database(f"lawc_test_{os.getpid()}_0123abcd_tpl", OLD, now=NOW)


def test_a_young_database_is_kept(is_leftover_database: IsLeftover, ended_pid: int) -> None:
    """Its process may run in a container, where this machine cannot see it."""
    young = NOW - timedelta(minutes=90)
    assert not is_leftover_database(f"lawc_test_{ended_pid}_0123abcd", young, now=NOW)


@pytest.mark.parametrize(
    "name",
    ["lawc", "postgres", "lawc_replay_w89", "lawc_test_mine", "lawc_test_{pid}_notes", "x{full}"],
)
def test_a_name_the_fixtures_do_not_make_is_kept(
    is_leftover_database: IsLeftover, ended_pid: int, name: str
) -> None:
    full = f"lawc_test_{ended_pid}_0123abcd"
    assert not is_leftover_database(name.format(pid=ended_pid, full=full), OLD, now=NOW)


def test_only_the_leftovers_are_dropped(
    server: psycopg.Connection,
    make_database: Callable[[str], str],
    drop_leftover_databases: DropLeftovers,
    ended_pid: int,
) -> None:
    token = uuid.uuid4().hex[:8]
    leftover = make_database(f"lawc_test_{ended_pid}_{token}")
    running = make_database(f"lawc_test_{os.getpid()}_{token}")

    # `token` keeps the test away from the databases of other test runs.
    assert drop_leftover_databases(containing=token) == []
    assert _exists(server, leftover)

    now = datetime.now(UTC) + LATER
    assert drop_leftover_databases(containing=token, now=now) == [leftover]
    assert not _exists(server, leftover)
    assert _exists(server, running)


def test_a_leftover_that_is_in_use_is_kept_and_stops_nothing(
    server: psycopg.Connection,
    make_database: Callable[[str], str],
    drop_leftover_databases: DropLeftovers,
    ended_pid: int,
) -> None:
    token = uuid.uuid4().hex[:8]
    in_use = make_database(f"lawc_test_{ended_pid}_{token}")
    free = make_database(f"lawc_test_{ended_pid}_{token}_tpl")
    now = datetime.now(UTC) + LATER

    with psycopg.connect(server.info.dsn, dbname=in_use, password=server.info.password):
        assert drop_leftover_databases(containing=token, now=now) == [free]

    assert _exists(server, in_use)
    assert not _exists(server, free)

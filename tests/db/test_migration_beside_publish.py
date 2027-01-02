"""Migrations on tables that are in use: 0012 and 0018, while a run publishes and people read.

The release before the migration is the one that publishes meanwhile, and today's code cannot run
on its schema. So the statements of a publish are here as plain SQL, in their order: first the
run's row, then the documents, the verdict on `run` last, and then the events.
"""

import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.exc import IntegrityError

ROOT = Path(__file__).resolve().parents[2]
TABLES = ("expression", "expression_provision", "watch", "change_event")
COLUMNS = {
    "expression": {"extent", "source_changed_on", "state", "state_since", "page_url"},
    "expression_provision": {"kind", "extent", "source_changed_on", "state"},
    "watch": {"work_class"},
}
COLLECTED = (
    "INSERT INTO source (key, name, jurisdiction) VALUES ('s', 's', 'XX')",
    "INSERT INTO run (source_id, kind, status, finished_at) "
    "SELECT id, 'manual', 'succeeded', now() FROM source",
    "INSERT INTO raw_snapshot (sha256, blob_key, size_bytes) VALUES (repeat('a', 64), 'k', 1)",
)
DOCUMENTS = (
    "SELECT id FROM run FOR UPDATE",
    "INSERT INTO work (source_id, jurisdiction, native_id, type) "
    "SELECT id, 'XX', 'A', 'act' FROM source",
    "INSERT INTO expression (work_id, native_id, language, valid_from, source_declared, "
    "authoritative, source_url, retrieved_at, raw_sha256, source_format, run_id) "
    "SELECT work.id, 'A@1', 'nl', '2026-01-01', true, false, 'https://x.test/', now(), "
    "repeat('a', 64), 'x', run.id FROM work, run",
    "INSERT INTO provision (work_id, path) SELECT id, 'art1' FROM work",
    "INSERT INTO provision_version (provision_id, language, text_sha256, text, search_config) "
    "SELECT id, 'nl', repeat('b', 64), 'Tekst.', 'dutch' FROM provision",
    "INSERT INTO expression_provision (expression_id, provision_id, provision_version_id, "
    "work_id, language, ordinal) SELECT expression.id, provision.id, provision_version.id, "
    "work.id, 'nl', 0 FROM expression, provision, provision_version, work",
)
VERDICT = "UPDATE run SET verdict = 'publishable', verdict_reason = 'ok'"
EVENT = (
    "INSERT INTO change_event (kind, work_id, expression_id, run_id) "
    "SELECT '{kind}', work.id, expression.id, run.id FROM work, expression, run"
)


@pytest.fixture
def engine(empty_database_url: str) -> Iterator[Engine]:
    engine = create_engine(empty_database_url)
    yield engine
    engine.dispose()


@pytest.fixture
def config(empty_database_url: str, make_alembic_config: Callable[[str], Config]) -> Config:
    return make_alembic_config(empty_database_url)


@pytest.fixture
def pool() -> Iterator[ThreadPoolExecutor]:
    with ThreadPoolExecutor() as pool:
        yield pool


def write(connection: Connection, *statements: str) -> None:
    for statement in statements:
        connection.execute(text(statement))


def until[T](found: Callable[[], T], seconds: float = 20) -> T:
    end = time.monotonic() + seconds
    while not (value := found()):
        assert time.monotonic() < end, "it did not happen"
        time.sleep(0.01)
    return value


def waits_for(engine: Engine, mode: str) -> set[str]:
    """The tables on which a session waits for this lock."""
    with engine.connect() as connection:
        rows = connection.execute(
            text("SELECT relation::regclass::text FROM pg_locks WHERE NOT granted AND mode = :m"),
            {"m": mode},
        )
        return set(rows.scalars())


def columns(engine: Engine, table: str) -> set[str]:
    query = "SELECT column_name FROM information_schema.columns WHERE table_name = :t"
    with engine.connect() as connection:
        return set(connection.execute(text(query), {"t": table}).scalars())


def everything(engine: Engine) -> dict[str, set[tuple[Any, ...]]]:
    """The version, the columns and the constraints of the whole database."""
    queries = {
        "version": "SELECT version_num FROM alembic_version",
        "columns": "SELECT table_name, column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = 'public'",
        "constraints": "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) "
        "FROM pg_constraint WHERE connamespace = 'public'::regnamespace",
    }
    with engine.connect() as connection:
        return {name: {*map(tuple, connection.execute(text(q)))} for name, q in queries.items()}


# --- while a run publishes ------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("before", "after", "mode"),
    [
        pytest.param("0011", "0012", "ShareLock", id="0012"),
        pytest.param("0016", "0018", "AccessExclusiveLock", id="0018"),
    ],
)
def test_it_waits_for_a_publish_without_a_deadlock(
    engine: Engine, config: Config, pool: ThreadPoolExecutor, before: str, after: str, mode: str
) -> None:
    """A migration that locks `run` first and then waits for the documents makes Postgres end one
    of the two: the publish writes its verdict on `run` last."""
    command.upgrade(config, before)
    with engine.begin() as connection:
        write(connection, *COLLECTED)
    with engine.begin() as publish:
        write(publish, *DOCUMENTS)
        migration = pool.submit(command.upgrade, config, after)
        until(lambda: "expression" in waits_for(engine, mode))
        write(publish, VERDICT, EVENT.format(kind="added"))
        assert not migration.done()
    migration.result(timeout=20)
    assert {row[0] for row in everything(engine)["version"]} == {after}
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT count(*) FROM change_event")) == 1


def test_0018_holds_up_a_reader_for_half_a_second_at_most(
    engine: Engine, config: Config, pool: ThreadPoolExecutor
) -> None:
    """The worst case: each table is busy, and comes free just after the migration asks for it. So
    it waits for the next one while it keeps the readers from the ones before."""
    command.upgrade(config, "0016")
    done = threading.Event()
    waited: list[float] = []

    def read() -> None:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as reader:
            while not done.is_set():
                start = time.monotonic()
                reader.execute(text("SELECT count(*) FROM expression"))
                waited.append(time.monotonic() - start)
                time.sleep(0.005)

    def busy(table: str) -> None:
        with engine.begin() as writer:
            writer.execute(text(f"LOCK TABLE {table} IN ROW EXCLUSIVE MODE"))
            held.wait()
            until(lambda: table in waits_for(engine, "AccessExclusiveLock"))
            time.sleep(0.3)

    held = threading.Barrier(len(TABLES) + 1)
    writers = [pool.submit(busy, table) for table in TABLES]
    held.wait(timeout=20)
    reading = pool.submit(read)
    try:
        command.upgrade(config, "0018")
    finally:
        done.set()
    for job in (*writers, reading):
        job.result(timeout=20)
    assert 0.05 < max(waited) < 0.75  # half a second, and what a busy machine adds


@pytest.mark.parametrize("superuser", [True, False])
def test_0018_can_end_an_autovacuum(
    engine: Engine, config: Config, caplog: pytest.LogCaptureFixture, superuser: bool
) -> None:
    """Postgres ends one only for a session that waited `deadlock_timeout`, a second by default,
    and each try here is shorter. Only a superuser may set it: another role goes on without it, and
    is told. The transaction is rolled back, and the role with it."""
    command.upgrade(config, "0016")
    caplog.set_level("INFO", logger="alembic")
    config.attributes["configure_logging"] = False
    with engine.connect() as connection:
        default = connection.scalar(text("SHOW deadlock_timeout"))
        if not superuser:
            role = f"lawc_test_{uuid.uuid4().hex[:12]}"
            write(connection, f"CREATE ROLE {role}", f"GRANT ALL ON SCHEMA public TO {role}")
            for table in (*TABLES, "alembic_version"):
                write(connection, f"ALTER TABLE {table} OWNER TO {role}")
            write(connection, f"SET LOCAL ROLE {role}")
        config.attributes["connection"] = connection
        command.upgrade(config, "0018")
        assert connection.scalar(text("SELECT version_num FROM alembic_version")) == "0018"
        setting = connection.scalar(text("SHOW deadlock_timeout"))
    told = [line for line in caplog.messages if "deadlock_timeout" in line]
    assert (setting, len(told)) == (("50ms", 0) if superuser else (default, 1))


# --- when it gives up -------------------------------------------------------------------------- #


@pytest.fixture
def upgrade(
    empty_database_url: str, tmp_path: Path
) -> Callable[[str], subprocess.CompletedProcess[str]]:
    """`alembic upgrade`, as the image runs it. This copy of 0018 differs only in how often it
    tries."""
    shutil.copy(ROOT / "alembic.ini", tmp_path)
    shutil.copytree(
        ROOT / "migrations", tmp_path / "migrations", ignore=shutil.ignore_patterns("__pycache__")
    )
    (script,) = (tmp_path / "migrations" / "versions").glob("0018_*.py")
    source = script.read_text(encoding="utf-8")
    for old, new in (("IN 1..120 LOOP", "IN 1..2 LOOP"), ("pg_sleep(1)", "pg_sleep(0.1)")):
        assert source.count(old) == 1
        source = source.replace(old, new)
    script.write_text(source, encoding="utf-8")

    def upgrade(to: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 - our own command
            [Path(sys.executable).with_name("alembic"), "upgrade", to],
            cwd=tmp_path,
            env={**os.environ, "LAWC_DATABASE_URL": empty_database_url},
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    return upgrade


def test_0018_gives_up_with_an_error_and_leaves_nothing_half_done(
    engine: Engine, config: Config, upgrade: Callable[[str], subprocess.CompletedProcess[str]]
) -> None:
    """Beside a session that never ends."""
    command.upgrade(config, "0016")
    before = everything(engine)
    for table in TABLES:  # the last one is asked for with the locks of the others in hand
        with engine.begin() as other:
            other.execute(text(f"LOCK TABLE {table} IN ROW EXCLUSIVE MODE"))
            failed = upgrade("head")
        assert failed.returncode != 0
        assert "another session uses the tables for too long" in failed.stderr
        assert everything(engine) == before, table
    assert before["version"] == {("0016",)}

    assert upgrade("0018").returncode == 0  # nothing is in the way of the next try
    assert everything(engine)["version"] == {("0018",)}


def test_the_migrations_before_0018_hold_no_lock_while_it_waits(
    engine: Engine, config: Config, upgrade: Callable[[str], subprocess.CompletedProcess[str]]
) -> None:
    """Each migration has a transaction of its own. In one for all, 0016 would shut out everybody
    who reads `source` or `run` for the minutes in which 0018 tries."""
    command.upgrade(config, "0015")
    with engine.begin() as other:
        other.execute(text("LOCK TABLE watch IN ROW EXCLUSIVE MODE"))
        assert upgrade("0018").returncode != 0
    assert everything(engine)["version"] == {("0016",)}


# --- up, down and up again ---------------------------------------------------------------------- #


def test_0018_goes_up_and_down_with_rows_in_every_table(engine: Engine, config: Config) -> None:
    command.upgrade(config, "0016")
    old = everything(engine)
    with engine.begin() as connection:
        write(connection, *COLLECTED, *DOCUMENTS, VERDICT, EVENT.format(kind="added"))
    for number in range(2):
        command.upgrade(config, "0018")
        for table, added in COLUMNS.items():
            new = columns(engine, table) - {c for t, c, _ in old["columns"] if t == table}
            assert new == added
        with engine.connect() as connection:
            for table in ("expression", "expression_provision"):  # nothing is filled
                names = ", ".join(sorted(COLUMNS[table]))
                query = f"SELECT count(*) FROM {table} WHERE num_nonnulls({names}) = 0"  # noqa: S608
                assert connection.scalar(text(query)) == 1
        for refused in (
            "UPDATE expression SET state = 'not_in_force'",
            "UPDATE expression SET state_since = '2026-01-01'",
            "UPDATE expression_provision SET kind = 'rules'",
            "UPDATE expression_provision SET state = 'no_longer_current'",
            EVENT.format(kind="changed"),
        ):
            with engine.connect() as connection, pytest.raises(IntegrityError):
                write(connection, refused)
        with engine.begin() as connection:  # the old rows can still be written
            write(
                connection,
                "UPDATE expression SET title = 'x', state = 'no_longer_current', "
                "state_since = '2026-01-01', extent = '{XX-N}'",
                "UPDATE expression_provision SET ordinal = 1, kind = 'rule'",
                EVENT.format(kind="state_changed"),
            )
        command.downgrade(config, "0016")
        back = everything(engine)
        assert (back["version"], back["columns"]) == (old["version"], old["columns"])
        assert {row[:2] for row in back["constraints"]} == {row[:2] for row in old["constraints"]}
        with engine.connect() as connection:  # events are never deleted
            kinds = connection.execute(text("SELECT kind FROM change_event ORDER BY id"))
            assert list(kinds.scalars()) == ["added", *["state_changed"] * (number + 1)]
        with engine.connect() as connection, pytest.raises(IntegrityError):
            write(connection, EVENT.format(kind="state_changed"))
    command.upgrade(config, "0018")

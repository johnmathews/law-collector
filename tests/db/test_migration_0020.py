"""Migration 0020: the amendments that are not in a law's text yet, and of which file each list is.

It takes `unapplied_effect`, which every answer about a law reads, for a moment, and keeps every
writer from `run`, `raw_snapshot` and `work`.
"""

import threading
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.exc import DBAPIError, IntegrityError

NEW = {
    *("language", "source_ref", "affecting_url", "affecting_provisions"),
    *("dates", "date_to_come", "run_id"),
}
ROWS = (
    "INSERT INTO source (key, name, jurisdiction) VALUES ('s', 's', 'XX')",
    "INSERT INTO run (source_id, kind, status, finished_at) "
    "SELECT id, 'manual', 'succeeded', now() FROM source",
    "INSERT INTO raw_snapshot (sha256, blob_key, size_bytes) VALUES (repeat('a', 64), 'k', 1)",
    "INSERT INTO work (source_id, jurisdiction, native_id, type) "
    "SELECT id, 'XX', 'W', 'act' FROM source",
)
OLD_ROW = "INSERT INTO unapplied_effect (work_id, affecting_ref) SELECT id, 'Act 5' FROM work"
NEW_ROW = (
    "INSERT INTO unapplied_effect (work_id, language, source_ref, affecting_ref, run_id) "
    "SELECT work.id, '{language}', '{ref}', 'Act 5', run.id FROM work, run"
)
TABLES = ("run", "raw_snapshot", "work", "unapplied_effect")
up_and_down = pytest.mark.parametrize(("start", "end"), [("0019", "0020"), ("0020", "0019")])
LIST = (
    "INSERT INTO effect_list (work_id, language, raw_sha256, retrieved_at, run_id) "
    "SELECT work.id, 'en', repeat('a', 64), now(), run.id FROM work, run"
)


@pytest.fixture
def engine(empty_database_url: str) -> Iterator[Engine]:
    engine = create_engine(empty_database_url)
    yield engine
    engine.dispose()


@pytest.fixture
def config(empty_database_url: str, make_alembic_config: Callable[[str], Config]) -> Config:
    return make_alembic_config(empty_database_url)


def write(connection: Connection, *statements: str) -> None:
    for statement in statements:
        connection.execute(text(statement))


def schema(engine: Engine) -> dict[str, set[tuple[Any, ...]]]:
    """Without the order of the columns, which a dropped and added column changes."""
    queries = {
        "version": "SELECT version_num FROM alembic_version",
        "columns": "SELECT table_name, column_name, data_type, is_nullable, column_default "
        "FROM information_schema.columns WHERE table_schema = 'public'",
        "constraints": "SELECT conrelid::regclass::text, conname, pg_get_constraintdef(oid) "
        "FROM pg_constraint WHERE connamespace = 'public'::regnamespace",
        "indexes": "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = 'public'",
    }
    with engine.connect() as connection:
        return {name: {*map(tuple, connection.execute(text(q)))} for name, q in queries.items()}


def test_0020_goes_up_down_and_up(engine: Engine, config: Config) -> None:
    command.upgrade(config, "0019")
    before = schema(engine)
    with engine.begin() as connection:
        write(connection, *ROWS)
    for _ in range(2):
        command.upgrade(config, "0020")
        after = schema(engine)
        added = {row[:2] for row in after["columns"]} - {row[:2] for row in before["columns"]}
        assert {name for table, name in added if table == "unapplied_effect"} == NEW
        assert {name for table, name in added if table == "effect_list"} == {
            *("work_id", "language", "raw_sha256", "retrieved_at", "run_id"),
        }
        with engine.begin() as connection:
            write(connection, *(NEW_ROW.format(language=code, ref="e1") for code in ("en", "cy")))
            write(connection, LIST)
            row = connection.execute(text("SELECT dates, date_to_come FROM unapplied_effect"))
            assert {(str(dates), to_come) for dates, to_come in row} == {("[]", False)}
        for twice in (NEW_ROW.format(language="en", ref="e1"), LIST):
            with engine.connect() as connection, pytest.raises(IntegrityError, match="unique"):
                write(connection, twice)
        with engine.connect() as connection, pytest.raises(IntegrityError, match="null value"):
            write(connection, OLD_ROW)
        command.downgrade(config, "0019")
        assert schema(engine) == before
    command.upgrade(config, "0020")


def test_0020_stops_when_there_is_a_row(engine: Engine, config: Config) -> None:
    """Nobody can say of which language and which file it is."""
    command.upgrade(config, "0019")
    before = schema(engine)
    with engine.begin() as connection:
        write(connection, *ROWS, OLD_ROW)
    with pytest.raises(DBAPIError, match="unapplied_effect has rows"):
        command.upgrade(config, "0020")
    assert schema(engine) == before
    with engine.begin() as connection:
        assert connection.scalar(text("SELECT count(*) FROM unapplied_effect")) == 1
        write(connection, "DELETE FROM unapplied_effect")
    command.upgrade(config, "0020")


def test_the_newest_come_from_an_index_that_holds_all_that_the_count_needs(
    engine: Engine, config: Config
) -> None:
    command.upgrade(config, "0020")
    indexes = {name: definition for name, definition in schema(engine)["indexes"]}
    assert "ix_unapplied_effect_work_id" not in indexes  # the two new ones start with the law too
    assert indexes["ix_unapplied_effect_newest"] == (
        "CREATE INDEX ix_unapplied_effect_newest ON public.unapplied_effect USING btree "
        "(work_id, language, observed_at DESC, in_force_on DESC NULLS LAST, id DESC) "
        "INCLUDE (expression_id)"
    )


@up_and_down
def test_0020_waits_for_a_publish_and_lets_it_finish(
    engine: Engine, config: Config, start: str, end: str
) -> None:
    """A publish holds the documents first and writes `run` last. A migration that took `run` and
    then waited for `work` would make Postgres end one of the two."""
    command.upgrade(config, start)
    with engine.begin() as connection:
        write(connection, *ROWS)
    move = command.upgrade if start < end else command.downgrade
    waiting = text(
        "SELECT count(*) FROM pg_locks WHERE NOT granted AND relation = 'work'::regclass"
    )
    with ThreadPoolExecutor(1) as pool:
        with engine.begin() as publish:
            write(publish, "UPDATE work SET type = 'law'")
            migration = pool.submit(move, config, end)
            until = time.monotonic() + 20
            with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as watcher:
                while not watcher.scalar(waiting):
                    assert time.monotonic() < until, "the migration did not ask for `work`"
                    time.sleep(0.01)
            write(publish, "UPDATE run SET verdict = 'publishable', verdict_reason = 'ok'")
            write(publish, "SELECT count(*) FROM unapplied_effect")
            assert not migration.done()
        migration.result(timeout=20)
    assert schema(engine)["version"] == {(end,)}


@up_and_down
def test_0020_holds_up_nobody_while_somebody_reads_for_longer(
    engine: Engine, config: Config, start: str, end: str
) -> None:
    """Who comes after the migration waits behind it. So it gives up its place, and tries again."""
    command.upgrade(config, start)
    with engine.begin() as connection:
        write(connection, *ROWS)
    move = command.upgrade if start < end else command.downgrade
    waiting = "SELECT count(*) FROM pg_locks WHERE NOT granted AND mode = 'AccessExclusiveLock'"
    done = threading.Event()

    def longest(statement: str) -> float:
        waited = [0.0]
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
            while not done.is_set():
                asked = time.monotonic()
                write(connection, statement)
                waited.append(time.monotonic() - asked)
                time.sleep(0.005)
        return max(waited)

    with ThreadPoolExecutor(3) as pool:
        others = [
            pool.submit(longest, "SELECT count(*) FROM unapplied_effect"),
            pool.submit(longest, "UPDATE run SET status = status"),
        ]
        try:
            with engine.connect() as long_read, engine.connect() as watcher:
                write(long_read, "SELECT count(*) FROM unapplied_effect")
                migration = pool.submit(move, config, end)
                until = time.monotonic() + 20
                while not watcher.scalar(text(waiting)):
                    assert time.monotonic() < until, "the migration asked for no lock"
                    time.sleep(0.005)
                time.sleep(1.5)
                assert not migration.done()
            migration.result(timeout=20)
        finally:
            done.set()
        for other in others:
            assert 0.05 < other.result(timeout=20) < 0.75  # an eighth, and a busy machine


@up_and_down
@pytest.mark.parametrize("superuser", [True, False])
def test_0020_can_end_an_autovacuum(
    engine: Engine,
    config: Config,
    caplog: pytest.LogCaptureFixture,
    start: str,
    end: str,
    superuser: bool,
) -> None:
    """As 0018 does: only a superuser may set `deadlock_timeout`. Another role goes on without it,
    and is told. The transaction is rolled back, and the role with it."""
    command.upgrade(config, start)
    move = command.upgrade if start < end else command.downgrade
    caplog.set_level("INFO", logger="alembic")
    config.attributes["configure_logging"] = False
    with engine.connect() as connection:
        default = connection.scalar(text("SHOW deadlock_timeout"))
        if not superuser:
            role = f"lawc_test_{uuid.uuid4().hex[:12]}"
            write(connection, f"CREATE ROLE {role}", f"GRANT ALL ON SCHEMA public TO {role}")
            lists = ("effect_list",) if start == "0020" else ()
            for table in (*TABLES, *lists, "alembic_version"):
                write(connection, f"ALTER TABLE {table} OWNER TO {role}")
            write(connection, f"SET LOCAL ROLE {role}")
        config.attributes["connection"] = connection
        move(config, end)
        assert connection.scalar(text("SELECT version_num FROM alembic_version")) == end
        setting = connection.scalar(text("SHOW deadlock_timeout"))
    told = [line for line in caplog.messages if "deadlock_timeout" in line]
    assert (setting, len(told)) == (("50ms", 0) if superuser else (default, 1))

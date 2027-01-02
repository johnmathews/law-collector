"""Migration 0019 builds three indexes while the API reads and a run writes. It waits for the
transactions of before it, gives up after a while, and mends an index that was left half built."""

import shutil
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import DBAPIError, OperationalError, SQLAlchemyError

ROOT = Path(__file__).resolve().parents[2]
ON = "CREATE INDEX {} ON public.{} USING btree {} WHERE ({} IS NOT NULL)"
INDEXES = {
    "ix_expression_state": ON.format("ix_expression_state", "expression", "(work_id)", "state"),
    "ix_expression_provision_kind": ON.format(
        "ix_expression_provision_kind", "expression_provision", "(kind, expression_id)", "kind"
    ),
    "ix_expression_provision_extent": ON.format(
        "ix_expression_provision_extent", "expression_provision", "(expression_id)", "extent"
    ),
}
VALID = dict.fromkeys(INDEXES, True)
ROWS = (
    "INSERT INTO source (key, name, jurisdiction) VALUES ('s', 's', 'XX')",
    "INSERT INTO raw_snapshot (sha256, blob_key, size_bytes) VALUES (repeat('a', 64), 'a', 1)",
    "INSERT INTO work (source_id, jurisdiction, native_id, type) "
    "SELECT id, 'XX', 'W', 'act' FROM source",
    "INSERT INTO expression (work_id, language, valid_from, source_declared, authoritative, "
    "source_url, retrieved_at, raw_sha256, source_format) SELECT id, 'nl', '2026-01-01', true, "
    "false, 'https://example.test', now(), repeat('a', 64), 'xml' FROM work",
    "INSERT INTO provision (work_id, path) SELECT id, '/art1' FROM work",
    "INSERT INTO provision_version (provision_id, language, text_sha256, text, search_config) "
    "SELECT id, 'nl', repeat('b', 64), 'De huur.', 'dutch' FROM provision",
    "INSERT INTO expression_provision (expression_id, provision_id, provision_version_id, "
    "work_id, language, ordinal) SELECT e.id, p.id, v.id, e.work_id, 'nl', 0 "
    "FROM expression e, provision p, provision_version v",
)
WRITE = {
    "expression": "UPDATE expression SET state = 'no_longer_current'",
    "expression_provision": "UPDATE expression_provision SET kind = 'rule', extent = '{XX-N}'",
}


@pytest.fixture
def config(empty_database_url: str, make_alembic_config: Callable[[str], Config]) -> Config:
    return make_alembic_config(empty_database_url)


@pytest.fixture
def engine(empty_database_url: str) -> Iterator[Engine]:
    engine = create_engine(empty_database_url)
    yield engine
    engine.dispose()


@pytest.fixture
def pool() -> Iterator[ThreadPoolExecutor]:
    with ThreadPoolExecutor() as pool:
        yield pool


def at(engine: Engine, config: Config, revision: str) -> None:
    """A database of `revision` with one document in it."""
    command.upgrade(config, revision)
    with engine.begin() as connection:
        for statement in ROWS:
            connection.execute(text(statement))


def version(engine: Engine) -> str:
    with engine.connect() as connection:
        return str(connection.scalar(text("SELECT version_num FROM alembic_version")))


def built(engine: Engine) -> dict[str, bool]:
    """Each of the three that exists, and whether it is valid."""
    query = (
        "SELECT indexrelid::regclass::text, indisvalid FROM pg_index "
        "WHERE indexrelid::regclass::text = ANY(:names)"
    )
    with engine.connect() as connection:
        rows = connection.execute(text(query), {"names": [*INDEXES]})
        return {name: valid for name, valid in rows}


def the_build_that_waits(engine: Engine, seconds: float = 10) -> int:
    """The session that waits for another transaction to end."""
    query = (
        "SELECT pid FROM pg_stat_activity WHERE datname = current_database() "
        "AND wait_event_type = 'Lock' AND query LIKE 'CREATE INDEX CONCURRENTLY%'"
    )
    end = time.monotonic() + seconds
    while True:
        with engine.connect() as connection:
            if pid := connection.scalar(text(query)):
                return int(pid)
        assert time.monotonic() < end, "no build waits"
        time.sleep(0.01)


def read_and_write(engine: Engine) -> None:
    """What the API and a run do with both tables. None of it may wait."""
    with engine.begin() as connection:
        connection.execute(text("SET LOCAL lock_timeout = '1s'"))
        for table, write in WRITE.items():
            assert connection.scalar(text(f"SELECT count(*) FROM {table}")) == 1  # noqa: S608
            assert connection.execute(text(write)).rowcount == 1


def found_by_index(engine: Engine) -> dict[str, int]:
    """How many rows each index finds."""
    queries = {
        "ix_expression_state": "SELECT work_id FROM expression WHERE state = 'no_longer_current'",
        "ix_expression_provision_kind": "SELECT expression_id FROM expression_provision "
        "WHERE kind = 'rule'",
        "ix_expression_provision_extent": "SELECT expression_id FROM expression_provision "
        "WHERE extent @> '{XX-N}'",
    }
    found = {}
    with engine.begin() as connection:
        connection.execute(text("SET LOCAL enable_seqscan = off"))
        for name, query in queries.items():
            plan = "\n".join(connection.scalars(text(f"EXPLAIN {query}")))
            assert name in plan, plan
            found[name] = len(connection.execute(text(query)).all())
    return found


# --- up and down ------------------------------------------------------------------------------ #


def test_it_goes_up_down_and_up_again(engine: Engine, config: Config) -> None:
    at(engine, config, "0018")
    read_and_write(engine)
    for _ in range(2):
        command.upgrade(config, "0019")
        assert (version(engine), built(engine)) == ("0019", VALID)
        with engine.connect() as connection:
            for name, definition in INDEXES.items():
                query = text("SELECT pg_get_indexdef(to_regclass(:name))")
                shown = str(connection.scalar(query, {"name": name}))
                assert shown.replace("((state)::text", "(state").replace("  ", " ") == definition
        assert found_by_index(engine) == dict.fromkeys(INDEXES, 1)
        command.downgrade(config, "0018")
        assert (version(engine), built(engine)) == ("0018", {})


def test_from_0016_the_columns_are_there_for_everybody_before_the_first_build(
    engine: Engine, config: Config, pool: ThreadPoolExecutor
) -> None:
    """One `upgrade head` for both. 0018 locks out every reader until it is committed, so 0019 may
    not wait inside its transaction."""
    at(engine, config, "0016")
    with engine.connect().execution_options(isolation_level="REPEATABLE READ") as old:
        old.execute(text("SELECT count(*) FROM source"))
        migration = pool.submit(command.upgrade, config, "0019")
        the_build_that_waits(engine)
        assert version(engine) == "0018"
        read_and_write(engine)
        assert not migration.done()
    migration.result(timeout=20)
    assert (version(engine), built(engine)) == ("0019", VALID)
    assert found_by_index(engine) == dict.fromkeys(INDEXES, 1)  # also what was written meanwhile


# --- while others work ------------------------------------------------------------------------ #


@pytest.mark.parametrize("table", WRITE)
def test_reading_and_writing_go_on_while_it_waits_for_a_publish(
    engine: Engine, config: Config, pool: ThreadPoolExecutor, table: str
) -> None:
    at(engine, config, "0018")
    with engine.begin() as publish:
        publish.execute(text(f"LOCK TABLE {table} IN ROW EXCLUSIVE MODE"))
        migration = pool.submit(command.upgrade, config, "0019")
        the_build_that_waits(engine)
        read_and_write(engine)
        assert not migration.done()
    migration.result(timeout=20)
    assert built(engine) == VALID
    assert found_by_index(engine) == dict.fromkeys(INDEXES, 1)


# --- when it does not get to the end ------------------------------------------------------------ #


def a_copy(tmp_path: Path, config: Config, old: str, new: str) -> Config:
    """The migrations with one thing changed in 0019."""
    shutil.copy(ROOT / "alembic.ini", tmp_path)
    shutil.copytree(
        ROOT / "migrations", tmp_path / "migrations", ignore=shutil.ignore_patterns("__pycache__")
    )
    (script,) = (tmp_path / "migrations" / "versions").glob("0019_*.py")
    source = script.read_text(encoding="utf-8")
    assert source.count(old) == 1
    script.write_text(source.replace(old, new), encoding="utf-8")
    copied = Config(str(tmp_path / "alembic.ini"))
    copied.attributes.update(config.attributes)
    return copied


@pytest.mark.parametrize("table", WRITE)
def test_the_wait_has_an_end_and_the_next_run_builds_again_what_was_left(
    engine: Engine, config: Config, pool: ThreadPoolExecutor, tmp_path: Path, table: str
) -> None:
    at(engine, config, "0018")
    impatient = a_copy(tmp_path, config, "'5min'", "'300ms'")
    with engine.begin() as never_ends:
        never_ends.execute(text(WRITE[table]))
        migration = pool.submit(command.upgrade, impatient, "0019")
        with pytest.raises(OperationalError, match="lock timeout"):
            migration.result(timeout=10)
        assert version(engine) == "0018"
        assert list(built(engine).values()).count(False) == 1  # the one it was building
    read_and_write(engine)

    command.upgrade(config, "0019")
    assert (version(engine), built(engine)) == ("0019", VALID)
    assert found_by_index(engine) == dict.fromkeys(INDEXES, 1)


@pytest.mark.parametrize("table", WRITE)
def test_after_a_build_that_was_cut_off_the_next_run_ends_with_valid_indexes(
    engine: Engine, config: Config, pool: ThreadPoolExecutor, table: str
) -> None:
    at(engine, config, "0018")
    with engine.begin() as publish:
        publish.execute(text(WRITE[table]))
        migration = pool.submit(command.upgrade, config, "0019")
        pid = the_build_that_waits(engine)
        with engine.begin() as connection:
            connection.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
        with pytest.raises(SQLAlchemyError):
            migration.result(timeout=20)
        assert version(engine) == "0018"
        assert list(built(engine).values()).count(False) == 1
    read_and_write(engine)

    command.upgrade(config, "0019")
    assert (version(engine), built(engine)) == ("0019", VALID)
    assert found_by_index(engine) == dict.fromkeys(INDEXES, 1)


def test_it_fails_when_an_index_is_not_valid_at_the_end(engine: Engine, config: Config) -> None:
    """Postgres ends a build that worked with a valid index. Here a trigger spoils the last one."""
    at(engine, config, "0018")
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE FUNCTION spoil() RETURNS event_trigger LANGUAGE plpgsql AS $$ BEGIN "
                "UPDATE pg_index SET indisvalid = false "
                "WHERE indexrelid = to_regclass('ix_expression_provision_extent'); END $$"
            )
        )
        connection.execute(
            text(
                "CREATE EVENT TRIGGER spoil ON ddl_command_end WHEN TAG IN ('CREATE INDEX') "
                "EXECUTE FUNCTION spoil()"
            )
        )
    with pytest.raises(DBAPIError, match="not a valid index: ix_expression_provision_extent"):
        command.upgrade(config, "0019")
    assert version(engine) == "0018"
    with engine.begin() as connection:
        connection.execute(text("DROP EVENT TRIGGER spoil"))
    command.upgrade(config, "0019")
    assert (version(engine), built(engine)) == ("0019", VALID)

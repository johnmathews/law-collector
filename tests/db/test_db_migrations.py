"""Alembic: one linear chain, upgrade and downgrade on a real Postgres, models in step."""

import io
import re
from collections.abc import Callable
from datetime import UTC, date, datetime
from hashlib import sha256
from typing import Any

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Column, Connection, Enum, MetaData, Text, create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.pool import NullPool

from lawc.db.models import Base
from lawc.runs.queue_schema import QUEUE_TABLES, include_name

M1_TABLES = {
    "change_event",
    "expression",
    "expression_provision",
    "fetch_state",
    "identifier_alias",
    "provision",
    "provision_version",
    "raw_snapshot",
    "run",
    "source",
    "tombstone",
    "unapplied_effect",
    "work",
}
# Migration 0003 adds the pipeline's staging table (W6).
STAGING_TABLES = {"staged_item"}
# Migration 0004 adds API keys and their daily usage (W13).
API_TABLES = {"api_key", "api_usage"}
# Migration 0005 adds the repair agent's budget record (W11).
HEALER_TABLES = {"agent_session"}
# Migration 0006 adds watches and webhook deliveries (W15).
WEBHOOK_TABLES = {"watch", "webhook_delivery", "webhook_attempt", "webhook_dispatch_state"}
# Migration 0007 adds the healer's incidents (W12).
INCIDENT_TABLES = {"incident"}
# Migration 0011 (W69): the repair agent's steps.
AGENT_RECORD_TABLES = {"agent_step"}
# Migration 0009 adds the pace of each portal and the record of its answers (W61).
FETCH_PACE_TABLES = {"fetch_host", "fetch_host_event", "fetch_slot", "fetch_issue"}
# Migration 0008 adds accounts, their web sessions and sign-in attempts (W17).
ACCOUNT_TABLES = {"account", "account_session", "login_attempt"}
# Migration 0012 (W75): versions that we know of and do not have.
MISSING_TABLES = {"missing_version"}
# Migration 0013 (W88): texts that do not say the same as their file.
TEXT_CHECK_TABLES = {"text_check"}
# Migration 0014 (W4): the answers of the runs that only keep daily copies.
FETCH_COPY_TABLES = {"fetch_copy"}
# Migration 0016 (W8): who released the first batch of a new source.
FIRST_BATCH_TABLES = {"first_batch_release"}
# Migration 0017 (W89): who repairs a problem of the daily email, and when.
NOTE_TABLES = {"repair_note"}
M1_FUNCTIONS = {
    "lawc_append_only",
    "lawc_change_event_serialize",
    "lawc_change_event_requires_publishable_run",
}
CHANGE_EVENT_TRIGGERS = {
    "change_event_append_only",
    "change_event_no_truncate",
    "change_event_serialize",
    "change_event_publishable_run",
}
# Constraint and index names follow lawc.db.models.base.NAMING_CONVENTION.
NAME_PATTERN = re.compile(r"^(pk|fk|uq|ck|ix)_[a-z0-9_]+$")


def _sync_url(async_url: str) -> str:
    return make_url(async_url).render_as_string(hide_password=False)


def _schema(url: str) -> dict[str, set[str]]:
    """Tables, extensions, lawc_* functions and change_event triggers in the public schema."""
    engine = create_engine(_sync_url(url), poolclass=NullPool)
    try:
        with engine.connect() as conn:
            return {
                "tables": set(
                    conn.scalars(
                        text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
                    )
                ),
                "extensions": set(conn.scalars(text("SELECT extname FROM pg_extension"))),
                "functions": set(
                    conn.scalars(text("SELECT proname FROM pg_proc WHERE proname LIKE 'lawc_%'"))
                ),
                "triggers": set(
                    conn.scalars(
                        text(
                            "SELECT tgname FROM pg_trigger "
                            "WHERE tgrelid = to_regclass('public.change_event') "
                            "AND NOT tgisinternal"
                        )
                    )
                ),
            }
    finally:
        engine.dispose()


def test_one_linear_chain_starting_at_0001(make_alembic_config: Callable[[str], Config]) -> None:
    script = ScriptDirectory.from_config(make_alembic_config("postgresql+psycopg://unused/x"))
    # W13, W15 and W17 add migrations after this one; Alembic needs a single head.
    assert script.get_bases() == ["0001"]
    assert len(script.get_heads()) == 1


def test_offline_sql_creates_the_extension_and_every_table(
    make_alembic_config: Callable[[str], Config],
) -> None:
    config = make_alembic_config("postgresql+psycopg://unused@localhost/unused")
    config.output_buffer = io.StringIO()
    command.upgrade(config, "head", sql=True)
    sql = config.output_buffer.getvalue()
    assert "CREATE EXTENSION IF NOT EXISTS vector" in sql
    tables = M1_TABLES | STAGING_TABLES | API_TABLES | HEALER_TABLES | WEBHOOK_TABLES
    tables |= INCIDENT_TABLES | ACCOUNT_TABLES | FETCH_PACE_TABLES | AGENT_RECORD_TABLES
    tables |= MISSING_TABLES | TEXT_CHECK_TABLES | FETCH_COPY_TABLES | FIRST_BATCH_TABLES
    tables |= NOTE_TABLES
    for table in tables:
        assert f"CREATE TABLE {table} " in sql, table


def test_upgrade_downgrade_upgrade(
    empty_database_url: str, make_alembic_config: Callable[[str], Config]
) -> None:
    config = make_alembic_config(empty_database_url)

    command.upgrade(config, "head")
    upgraded = _schema(empty_database_url)
    # Migration 0002 adds procrastinate's queue tables (W5), 0003 the staging table (W6),
    # 0004 the API's keys and usage (W13), 0005 the agent's budget record (W11), 0006
    # watches and webhook deliveries (W15), 0007 the healer's incidents (W12), 0008
    # accounts (W17), 0009 the pace of each portal (W61), 0011 the agent's steps (W69),
    # 0012 the versions we do not have (W75), 0013 the texts that differ (W88),
    # 0014 the daily copies (W4), 0016 the release of a first batch (W8),
    # 0017 the notes about repairs (W89).
    assert upgraded["tables"] == (
        M1_TABLES
        | QUEUE_TABLES
        | STAGING_TABLES
        | API_TABLES
        | HEALER_TABLES
        | WEBHOOK_TABLES
        | INCIDENT_TABLES
        | ACCOUNT_TABLES
        | FETCH_PACE_TABLES
        | AGENT_RECORD_TABLES
        | MISSING_TABLES
        | TEXT_CHECK_TABLES
        | FETCH_COPY_TABLES
        | FIRST_BATCH_TABLES
        | NOTE_TABLES
        | {"alembic_version"}
    )
    assert "vector" in upgraded["extensions"]
    assert upgraded["functions"] == M1_FUNCTIONS
    assert upgraded["triggers"] == CHANGE_EVENT_TRIGGERS

    command.downgrade(config, "base")
    downgraded = _schema(empty_database_url)
    assert downgraded["tables"] == {"alembic_version"}
    assert "vector" not in downgraded["extensions"]
    assert downgraded["functions"] == set()

    command.upgrade(config, "head")
    assert _schema(empty_database_url) == upgraded


def test_0004_downgrades_to_0003_and_back(
    empty_database_url: str, make_alembic_config: Callable[[str], Config]
) -> None:
    config = make_alembic_config(empty_database_url)
    command.upgrade(config, "head")
    command.downgrade(config, "0003")
    tables = _schema(empty_database_url)["tables"]
    assert not tables & API_TABLES
    assert tables >= STAGING_TABLES
    command.upgrade(config, "0004")
    assert _schema(empty_database_url)["tables"] >= API_TABLES


def test_0005_downgrades_to_0004_and_back(
    empty_database_url: str, make_alembic_config: Callable[[str], Config]
) -> None:
    config = make_alembic_config(empty_database_url)
    command.upgrade(config, "head")
    command.downgrade(config, "0004")
    tables = _schema(empty_database_url)["tables"]
    assert not tables & HEALER_TABLES
    assert tables >= API_TABLES
    command.upgrade(config, "0005")
    assert _schema(empty_database_url)["tables"] >= HEALER_TABLES


def test_0006_downgrades_to_0005_and_back(
    empty_database_url: str, make_alembic_config: Callable[[str], Config]
) -> None:
    config = make_alembic_config(empty_database_url)
    command.upgrade(config, "head")
    command.downgrade(config, "0005")
    tables = _schema(empty_database_url)["tables"]
    assert not tables & WEBHOOK_TABLES
    assert tables >= HEALER_TABLES
    command.upgrade(config, "0006")
    assert _schema(empty_database_url)["tables"] >= WEBHOOK_TABLES
    # The dispatcher's one cursor row is there from the start.
    engine = create_engine(_sync_url(empty_database_url), poolclass=NullPool)
    try:
        with engine.connect() as conn:
            rows = conn.execute(text("SELECT id, last_event_id FROM webhook_dispatch_state")).all()
    finally:
        engine.dispose()
    assert [tuple(row) for row in rows] == [(1, 0)]


def test_0007_downgrades_to_0006_and_back(
    empty_database_url: str, make_alembic_config: Callable[[str], Config]
) -> None:
    config = make_alembic_config(empty_database_url)
    command.upgrade(config, "head")
    command.downgrade(config, "0006")
    tables = _schema(empty_database_url)["tables"]
    assert not tables & INCIDENT_TABLES
    assert tables >= WEBHOOK_TABLES | HEALER_TABLES
    command.upgrade(config, "0007")
    assert _schema(empty_database_url)["tables"] >= INCIDENT_TABLES
    # One incident per source that is not healed: a partial unique index.
    engine = create_engine(_sync_url(empty_database_url), poolclass=NullPool)
    try:
        with engine.connect() as conn:
            index = conn.scalar(
                text("SELECT indexdef FROM pg_indexes WHERE indexname = :name"),
                {"name": "ix_incident_source_key_active"},
            )
    finally:
        engine.dispose()
    assert index is not None
    assert "UNIQUE" in index
    assert "WHERE" in index and "healed" in index


def test_0007_downgrade_turns_no_content_into_error_first(
    empty_database_url: str, make_alembic_config: Callable[[str], Config]
) -> None:
    # 0007 also lets fetch_state record a 204 as `no_content` (plan §10). Its downgrade
    # maps those rows to `error` before it narrows the CHECK, so it works with data.
    config = make_alembic_config(empty_database_url)
    command.upgrade(config, "head")
    engine = create_engine(_sync_url(empty_database_url), poolclass=NullPool)
    insert = text(
        "INSERT INTO fetch_state (source_id, url, last_outcome, last_status) "
        "VALUES (1, :url, 'no_content', 204)"
    )
    try:
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO source (key, name, jurisdiction) VALUES ('s', 'S', 'NL')")
            )
            conn.execute(insert, {"url": "https://example.test/"})
        command.downgrade(config, "0006")
        with engine.connect() as conn:
            outcome = conn.scalar(text("SELECT last_outcome FROM fetch_state"))
        assert outcome == "error"
        with (
            pytest.raises(IntegrityError, match="ck_fetch_state_last_outcome"),
            engine.begin() as conn,
        ):
            conn.execute(insert, {"url": "https://example.test/other"})
        command.upgrade(config, "0007")
        with engine.begin() as conn:
            conn.execute(insert, {"url": "https://example.test/other"})
    finally:
        engine.dispose()


def _api_key_columns(url: str) -> set[str]:
    engine = create_engine(_sync_url(url), poolclass=NullPool)
    try:
        with engine.connect() as conn:
            return set(
                conn.scalars(
                    text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'api_key'"
                    )
                )
            )
    finally:
        engine.dispose()


def test_0008_downgrades_to_0007_and_back_keeping_the_keys(
    empty_database_url: str, make_alembic_config: Callable[[str], Config]
) -> None:
    config = make_alembic_config(empty_database_url)
    command.upgrade(config, "head")
    engine = create_engine(_sync_url(empty_database_url), poolclass=NullPool)
    key = (
        "INSERT INTO api_key (prefix, key_sha256, owner) "
        "VALUES ('abcdefabcdef', repeat('a', 64), 'ana@example.com')"
    )
    try:
        with engine.begin() as conn:
            conn.execute(text(key))
            account = conn.scalar(
                text(
                    "INSERT INTO account (email, password_hash) "
                    "VALUES ('ana@example.com', '$argon2id$v=19$x') RETURNING id"
                )
            )
            conn.execute(text("UPDATE api_key SET account_id = :id"), {"id": account})
        command.downgrade(config, "0007")
        tables = _schema(empty_database_url)["tables"]
        assert not tables & ACCOUNT_TABLES
        assert "account_id" not in _api_key_columns(empty_database_url)
        with engine.connect() as conn:
            assert conn.scalar(text("SELECT count(*) FROM api_key")) == 1
        command.upgrade(config, "0008")
        assert _schema(empty_database_url)["tables"] >= ACCOUNT_TABLES
        assert "account_id" in _api_key_columns(empty_database_url)
        with engine.connect() as conn:
            assert conn.scalar(text("SELECT account_id FROM api_key")) is None
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("statement", "constraint"),
    [
        (
            "INSERT INTO account (email, password_hash) VALUES ('Ana@example.com', '$argon2id$x')",
            "ck_account_email_lowercase",
        ),
        (
            "INSERT INTO account (email, password_hash) VALUES ('', '$argon2id$x')",
            "ck_account_email_not_empty",
        ),
        (
            "INSERT INTO account (email, password_hash) VALUES ('a@b.nl', 'plain')",
            "ck_account_password_hash_argon2id",
        ),
        (
            "INSERT INTO account_session (account_id, token_sha256, expires_at, last_seen_at) "
            "VALUES (1, 'not-hex', now() + interval '1 day', now())",
            "ck_account_session_token_sha256_hex",
        ),
        (
            "INSERT INTO account_session (account_id, token_sha256, created_at, expires_at, "
            "last_seen_at) VALUES (1, repeat('b', 64), now(), now() - interval '1 day', now())",
            "ck_account_session_expires_after_created",
        ),
    ],
)
def test_0008_constraints_guard_accounts_and_sessions(
    empty_database_url: str,
    make_alembic_config: Callable[[str], Config],
    statement: str,
    constraint: str,
) -> None:
    command.upgrade(make_alembic_config(empty_database_url), "head")
    engine = create_engine(_sync_url(empty_database_url), poolclass=NullPool)
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO account (email, password_hash) "
                    "VALUES ('ana@example.com', '$argon2id$x')"
                )
            )
        with pytest.raises(IntegrityError, match=constraint), engine.begin() as conn:
            conn.execute(text(statement))
    finally:
        engine.dispose()


def _enum_checks(connection: Connection) -> dict[str, set[str]]:
    rows = connection.execute(
        text(
            "SELECT conname, pg_get_constraintdef(c.oid) FROM pg_constraint c "
            "JOIN pg_namespace n ON n.oid = c.connamespace "
            "WHERE n.nspname = 'public' AND c.contype = 'c'"
        )
    )
    return {name: set(re.findall(r"'([a-z_]+)'::", definition)) for name, definition in rows}


async def test_every_enum_check_allows_exactly_the_models_values(engine: AsyncEngine) -> None:
    # compare_metadata does not compare CHECK constraints, so a text_enum's values are
    # checked here: the database must allow each model enum's values, no more, no fewer.
    async with engine.connect() as conn:
        checks = await conn.run_sync(_enum_checks)
    expected = {
        f"ck_{table.name}_{column.type.name}": set(column.type.enums)
        for table in Base.metadata.sorted_tables
        for column in table.columns
        if isinstance(column.type, Enum)
    }
    assert expected["ck_fetch_state_last_outcome"] >= {"no_content"}
    assert {name: checks.get(name) for name in expected} == expected


def _index_names(url: str, table: str) -> set[str]:
    engine = create_engine(_sync_url(url), poolclass=NullPool)
    try:
        with engine.connect() as conn:
            return set(
                conn.scalars(
                    text("SELECT indexname FROM pg_indexes WHERE tablename = :t"), {"t": table}
                )
            )
    finally:
        engine.dispose()


def test_0006_indexes_expressions_by_publication_date(
    empty_database_url: str, make_alembic_config: Callable[[str], Config]
) -> None:
    """`/v1/publications?date=` reads expressions by `published_on`, then by id."""
    config = make_alembic_config(empty_database_url)
    command.upgrade(config, "head")
    index = "ix_expression_published_on_id"
    assert index in _index_names(empty_database_url, "expression")
    command.downgrade(config, "0005")
    assert index not in _index_names(empty_database_url, "expression")


def test_0006_gives_each_watch_its_fairness_state(
    empty_database_url: str, make_alembic_config: Callable[[str], Config]
) -> None:
    """docs/webhooks.md §4: the lease of a watch's one request in flight, its breaker, and
    the index that finds its oldest pending delivery."""
    config = make_alembic_config(empty_database_url)
    command.upgrade(config, "head")
    engine = create_engine(_sync_url(empty_database_url), poolclass=NullPool)
    try:
        with engine.connect() as conn:
            columns = {
                row.column_name: (row.data_type, row.is_nullable, row.column_default)
                for row in conn.execute(
                    text(
                        "SELECT column_name, data_type, is_nullable, column_default "
                        "FROM information_schema.columns WHERE table_name = 'watch' "
                        "AND column_name IN "
                        "('sending_until', 'consecutive_failures', 'paused_until')"
                    )
                )
            }
            index = conn.scalar(
                text(
                    "SELECT indexdef FROM pg_indexes "
                    "WHERE indexname = 'ix_webhook_delivery_pending_watch_id_id'"
                )
            )
    finally:
        engine.dispose()
    assert columns == {
        "sending_until": ("timestamp with time zone", "YES", None),
        "consecutive_failures": ("bigint", "NO", "'0'::bigint"),
        "paused_until": ("timestamp with time zone", "YES", None),
    }
    assert index is not None
    assert "(watch_id, id)" in index and "WHERE" in index and "'pending'" in index
    command.downgrade(config, "0005")
    assert not _schema(empty_database_url)["tables"] & WEBHOOK_TABLES


def test_0011_keeps_the_sessions_of_before_and_their_money(
    empty_database_url: str, make_alembic_config: Callable[[str], Config]
) -> None:
    config = make_alembic_config(empty_database_url)
    command.upgrade(config, "0010")
    engine = create_engine(_sync_url(empty_database_url), poolclass=NullPool)
    money = text("SELECT status, spent_usd FROM agent_session WHERE session_key = 'before'")
    try:
        with engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO agent_session (session_key, source_key, model, month, status, "
                    "monthly_cap_usd, session_cap_usd, reserved_usd, spent_usd, started_at, "
                    "finished_at) VALUES ('before', 'nl_bwb', 'm', '2026-12-01', 'finished', "
                    "50, 5, 5, 1.25, now(), now())"
                )
            )
        command.upgrade(config, "0011")
        with engine.begin() as conn:
            row = conn.execute(
                text("SELECT ended, attempt, steps, steps_missing, spent_is_cap FROM agent_session")
            ).one()
            assert tuple(row) == (None, None, 0, 0, False)
            conn.execute(
                text(
                    "INSERT INTO agent_step (session_id, nth, at, content) "
                    "SELECT id, 1, now(), '{}' FROM agent_session"
                )
            )
        command.downgrade(config, "0010")
        assert not _schema(empty_database_url)["tables"] & AGENT_RECORD_TABLES
        with engine.connect() as conn:
            assert [str(value) for value in conn.execute(money).one()] == ["finished", "1.250000"]
        command.upgrade(config, "0011")
        assert _schema(empty_database_url)["tables"] >= AGENT_RECORD_TABLES
    finally:
        engine.dispose()


def test_0014_downgrades_to_0013_and_back(
    empty_database_url: str, make_alembic_config: Callable[[str], Config]
) -> None:
    """The table goes, and the files that the copies name keep their rows."""
    config = make_alembic_config(empty_database_url)
    command.upgrade(config, "head")
    engine = create_engine(empty_database_url)
    fill = (
        "INSERT INTO source (key, name, jurisdiction) VALUES ('s', 's', 'XX')",
        "INSERT INTO run (source_id, kind) SELECT id, 'scheduled' FROM source",
        "INSERT INTO raw_snapshot (sha256, blob_key, size_bytes) VALUES (repeat('a', 64), 'k', 1)",
        "INSERT INTO fetch_copy (run_id, source_id, fetched_at, status, outcome, request_key, "
        "raw_sha256) SELECT id, source_id, now(), 200, 'ok', 'https://x.test/', repeat('a', 64) "
        "FROM run",
    )
    try:
        with engine.begin() as conn:
            for statement in fill:
                conn.execute(text(statement))
            stored = conn.execute(text("SELECT request_hash::text FROM fetch_copy")).scalar_one()
        assert stored.replace("-", "") == "4f793e245209fd3c03ca92eee59bb89d"  # md5 of the key
        command.downgrade(config, "0013")
        assert not _schema(empty_database_url)["tables"] & FETCH_COPY_TABLES
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM raw_snapshot")).scalar_one() == 1
        command.upgrade(config, "0014")
        assert _schema(empty_database_url)["tables"] >= FETCH_COPY_TABLES
    finally:
        engine.dispose()


def test_a_portal_that_is_slow_stays_slow_through_the_percentage(
    empty_database_url: str, make_alembic_config: Callable[[str], Config]
) -> None:
    """Migration 0015: up, down and up again, with a row that is slow and one percentage."""
    config = make_alembic_config(empty_database_url)
    command.upgrade(config, "0014")
    engine = create_engine(empty_database_url)
    read = text("SELECT slow_until IS NOT NULL, slow_percent FROM fetch_host")
    try:
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO fetch_host (host, slow_until) VALUES ('a.test', now())"))
        command.upgrade(config, "0015")
        with engine.begin() as conn:
            assert conn.execute(read).one() == (True, None)
            conn.execute(text("UPDATE fetch_host SET slow_percent = 80"))
        with engine.connect() as conn, pytest.raises(IntegrityError):
            conn.execute(text("UPDATE fetch_host SET slow_percent = 0"))
        command.downgrade(config, "0014")
        command.upgrade(config, "0015")
        with engine.connect() as conn:
            assert conn.execute(read).one() == (True, None)
    finally:
        engine.dispose()


def test_0016_adds_one_empty_table_and_takes_it_away(
    empty_database_url: str, make_alembic_config: Callable[[str], Config]
) -> None:
    """One release for each source, with who and why. Nothing else changes, either way."""
    config = make_alembic_config(empty_database_url)
    command.upgrade(config, "0015")
    before = _schema(empty_database_url)
    command.upgrade(config, "0016")
    assert _schema(empty_database_url)["tables"] - before["tables"] == FIRST_BATCH_TABLES
    engine = create_engine(empty_database_url)
    release = (
        "INSERT INTO first_batch_release (source_id, run_id, works, released_by, why) "
        "SELECT source_id, id, {works}, '{by}', '{why}' FROM run"
    )
    try:
        with engine.begin() as conn:
            for statement in (
                "INSERT INTO source (key, name, jurisdiction) VALUES ('s', 's', 'XX')",
                "INSERT INTO run (source_id, kind) SELECT id, 'manual' FROM source",
            ):
                conn.execute(text(statement))
            assert conn.execute(text("SELECT count(*) FROM first_batch_release")).scalar_one() == 0
        for wrong in ((0, "Ann", "ok"), (200, "", "ok"), (200, " ", "ok"), (200, "Ann", " ")):
            works, by, why = wrong
            with engine.connect() as conn, pytest.raises(IntegrityError):
                conn.execute(text(release.format(works=works, by=by, why=why)))
        with engine.begin() as conn:
            conn.execute(text(release.format(works=200, by="Ann", why="it is right")))
            when = conn.execute(text("SELECT released_at FROM first_batch_release")).scalar_one()
            assert when is not None
        with engine.connect() as conn, pytest.raises(IntegrityError):  # one for each source
            conn.execute(text(release.format(works=200, by="Ben", why="again")))
        command.downgrade(config, "0015")
        assert _schema(empty_database_url) == before
        with engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM run")).scalar_one() == 1
        command.upgrade(config, "0016")
    finally:
        engine.dispose()


def test_0017_adds_one_empty_table_and_takes_it_away(
    empty_database_url: str, make_alembic_config: Callable[[str], Config]
) -> None:
    """One note for each thing of a source, with a time or a day or neither. Nothing else changes,
    either way."""
    config = make_alembic_config(empty_database_url)
    command.upgrade(config, "0016")
    before = _schema(empty_database_url)
    command.upgrade(config, "0017")
    assert _schema(empty_database_url)["tables"] - before["tables"] == NOTE_TABLES
    engine = create_engine(empty_database_url)
    note = (
        "INSERT INTO repair_note (source_id, about, who, what, live_at, live_on) "
        "SELECT id, '{}', '{}', '{}', {}, {} FROM source"
    )
    try:
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO source (key, name, jurisdiction) VALUES ('s', 's', 'XX')")
            )
            assert conn.execute(text("SELECT count(*) FROM repair_note")).scalar_one() == 0
        for wrong in (
            (" ", "Ann", "ok", "NULL", "NULL"),
            ("a", "", "ok", "NULL", "NULL"),
            ("a", "Ann", " ", "NULL", "NULL"),
            ("a", "Ann", "ok", "now()", "current_date"),
        ):
            with engine.connect() as conn, pytest.raises(IntegrityError):
                conn.execute(text(note.format(*wrong)))
        with engine.begin() as conn:
            conn.execute(text(note.format("a", "Ann", "ok", "now()", "NULL")))
            conn.execute(text(note.format("b", "Ann", "ok", "NULL", "current_date")))
            conn.execute(text(note.format("c", "Ann", "ok", "NULL", "NULL")))
        with engine.connect() as conn, pytest.raises(IntegrityError):  # one for each thing
            conn.execute(text(note.format("a", "Ben", "again", "NULL", "NULL")))
        command.downgrade(config, "0016")
        assert _schema(empty_database_url) == before
        command.upgrade(config, "0017")
    finally:
        engine.dispose()


def test_0021_fills_the_marked_texts_and_can_be_run_again(
    empty_database_url: str, make_alembic_config: Callable[[str], Config]
) -> None:
    """Only a text with signs in a version that says so gets the second vector. An index that a
    stopped build left invalid is built again."""
    config = make_alembic_config(empty_database_url)
    command.upgrade(config, "0017")
    before = _schema(empty_database_url)
    engine = create_engine(empty_database_url)
    found = text(
        "SELECT p.path, v.marked_search @@ phraseto_tsquery('dutch', 'richtlijn 2009 vogels'), "
        "v.marked_search @@ phraseto_tsquery('dutch', 'richtlijn 79 vogels') "
        "FROM provision_version v JOIN provision p ON p.id = v.provision_id "
        "WHERE v.marked_search IS NOT NULL"
    )
    try:
        with engine.begin() as conn:
            _marked_texts(conn)
        for _ in range(2):
            command.upgrade(config, "0021")
            with engine.begin() as conn:
                assert [tuple(row) for row in conn.execute(found)] == [("marked-a", True, True)]
                valid = text(
                    "SELECT indisvalid FROM pg_index WHERE indexrelid = "
                    "'ix_provision_version_marked_search'::regclass"
                )
                assert conn.execute(valid).scalar_one() is True
                # As after a stop half-way: the column and a bad index are there, the version not.
                conn.execute(text("UPDATE alembic_version SET version_num = '0017'"))
                conn.execute(
                    text(
                        "UPDATE pg_index SET indisvalid = false WHERE indexrelid = "
                        "'ix_provision_version_marked_search'::regclass"
                    )
                )
        command.upgrade(config, "0021")
        command.downgrade(config, "0017")
        assert _schema(empty_database_url) == before
    finally:
        engine.dispose()


def test_0021_gives_up_when_a_run_holds_the_table_and_works_afterwards(
    empty_database_url: str, make_alembic_config: Callable[[str], Config]
) -> None:
    """Every reader would wait behind a migration that waits for the table."""
    config = make_alembic_config(empty_database_url)
    command.upgrade(config, "0017")
    before = _schema(empty_database_url)
    engine = create_engine(empty_database_url)
    try:
        with engine.begin() as conn:
            conn.execute(text("LOCK TABLE provision_version IN ROW EXCLUSIVE MODE"))
            with pytest.raises(OperationalError, match="lock timeout"):
                command.upgrade(config, "0021")
        assert _schema(empty_database_url) == before
        command.upgrade(config, "0021")
    finally:
        engine.dispose()


def _marked_texts(conn: Connection) -> None:
    """A marked and another version, each with a text with signs (a) and one without (b)."""

    def new(table: str, returning: str = "id", **values: object) -> Any:
        names, marks = ", ".join(values), ", ".join(f":{name}" for name in values)
        insert = f"INSERT INTO {table} ({names}) VALUES ({marks}) RETURNING {returning}"  # noqa: S608
        return conn.execute(text(insert), values).scalar_one()

    at, day = datetime(2027, 1, 1, tzinfo=UTC), date(2027, 1, 1)
    source = new("source", key="s", name="s", jurisdiction="XX")
    for name, metadata in (("marked", '{"marked_changes": true}'), ("other", "{}")):
        sha = sha256(name.encode()).hexdigest()
        new("raw_snapshot", "sha256", sha256=sha, blob_key=name, media_type="x", size_bytes=1)
        work = new("work", source_id=source, native_id=name, jurisdiction="XX", type="act")
        expression = new(
            "expression",
            work_id=work,
            native_id=name,
            language="nl",
            valid_from=day,
            source_declared=True,
            authoritative=True,
            source_format="x",
            raw_sha256=sha,
            source_url="u",
            retrieved_at=at,
            observed_at=at,
            source_metadata=metadata,
        )
        texts = {"a": "Richtlijn [-79-]{+2009+} Vogels", "b": "Richtlijn 2009 Vogels"}
        for ordinal, (part, body) in enumerate(texts.items()):
            provision = new("provision", work_id=work, path=f"{name}-{part}")
            version = new(
                "provision_version",
                provision_id=provision,
                language="nl",
                text_sha256=sha256(body.encode()).hexdigest(),
                text=body,
                search_config="dutch",
            )
            new(
                "expression_provision",
                "ordinal",
                expression_id=expression,
                provision_id=provision,
                provision_version_id=version,
                work_id=work,
                language="nl",
                ordinal=ordinal,
            )


def _diff(connection: Connection, metadata: MetaData) -> list[object]:
    # The same filter as migrations/env.py: procrastinate's tables are not models.
    context = MigrationContext.configure(
        connection,
        opts={"compare_type": True, "compare_server_default": True, "include_name": include_name},
    )
    return list(compare_metadata(context, metadata))


async def test_models_and_migrations_agree(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        diff = await conn.run_sync(_diff, Base.metadata)
    assert diff == []


async def test_the_comparison_sees_a_drifted_model(engine: AsyncEngine) -> None:
    drifted = MetaData(naming_convention=Base.metadata.naming_convention)
    for table in Base.metadata.sorted_tables:
        table.to_metadata(drifted)
    drifted.tables["work"].append_column(Column("not_in_the_migration", Text))
    async with engine.connect() as conn:
        diff = await conn.run_sync(_diff, drifted)
    assert [entry[0] for entry in diff if isinstance(entry, tuple)] == ["add_column"]


async def test_every_constraint_and_index_follows_the_naming_convention(
    engine: AsyncEngine,
) -> None:
    async with engine.connect() as conn:
        constraints = (
            await conn.scalars(
                text(
                    "SELECT conname FROM pg_constraint c JOIN pg_namespace n "
                    "ON n.oid = c.connamespace WHERE n.nspname = 'public' "
                    "AND c.conrelid <> to_regclass('public.alembic_version') "
                    "AND c.conrelid::regclass::text NOT LIKE 'procrastinate\\_%'"
                )
            )
        ).all()
        indexes = (
            await conn.scalars(
                text(
                    "SELECT indexname FROM pg_indexes WHERE schemaname = 'public' "
                    "AND tablename <> 'alembic_version' "
                    "AND tablename NOT LIKE 'procrastinate\\_%'"
                )
            )
        ).all()
    names = [*constraints, *indexes]
    assert names
    assert [name for name in names if not NAME_PATTERN.match(name)] == []

"""M1 schema: sources, runs, fetch state, works, versions, provisions, change feed.

Revision ID: 0001
Revises:
Create Date: 2026-12-14

Creates the pgvector extension (unused until M1.1, installed now so the schema does not
have to move), every M1 table, and three trigger functions that guard `change_event`:

- `lawc_append_only`: rejects UPDATE, DELETE and TRUNCATE.
- `lawc_change_event_serialize`: one writer at a time, so event ids become visible in
  increasing order and a reader paging by id never skips one.
- `lawc_change_event_requires_publishable_run`: an event from a run must come from a run
  whose verdict is `publishable` (ADR-0007).

Downgrade drops all of it, extension included. docs/data-model.md describes the schema.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

RUN_KINDS = ("scheduled", "manual", "backfill")
RUN_STATUSES = ("running", "succeeded", "failed", "cancelled")
RUN_VERDICTS = ("publishable", "quarantined", "held", "blocked")
FETCH_OUTCOMES = ("ok", "not_modified", "blocked", "not_found", "gone", "throttled", "error")
CHANGE_KINDS = ("added", "modified", "removed", "renumbered", "withdrawn")
TOMBSTONE_REASONS = ("source_withdrawn", "takedown")

SHA256_HEX = "~ '^[0-9a-f]{64}$'"
LANGUAGE_CODE = "~ '^[a-z]{2,3}$'"


def _one_of(column: str, values: tuple[str, ...], table: str) -> sa.CheckConstraint:
    allowed = ", ".join(f"'{value}'" for value in values)
    return sa.CheckConstraint(f"{column} IN ({allowed})", name=op.f(f"ck_{table}_{column}"))


def _id() -> sa.Column[int]:
    return sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False)


def _now(name: str) -> sa.Column[object]:
    return sa.Column(
        name, sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
    )


def _json(name: str) -> sa.Column[object]:
    return sa.Column(
        name,
        postgresql.JSONB(astext_type=sa.Text()),
        server_default=sa.text("'{}'::jsonb"),
        nullable=False,
    )


APPEND_ONLY = """
CREATE FUNCTION lawc_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% is append-only: % is not allowed', TG_TABLE_NAME, TG_OP
        USING ERRCODE = 'restrict_violation';
END
$$
"""

SERIALIZE = """
CREATE FUNCTION lawc_change_event_serialize() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    -- Runs once per INSERT statement, before any row draws its id. The lock is held
    -- until the transaction ends, so the next writer draws its ids only after this
    -- transaction's ids are visible.
    PERFORM pg_advisory_xact_lock(hashtext('lawc'), hashtext('change_event'));
    RETURN NULL;
END
$$
"""

REQUIRES_PUBLISHABLE_RUN = """
CREATE FUNCTION lawc_change_event_requires_publishable_run() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.run_id IS NOT NULL THEN
        -- FOR SHARE: the verdict cannot change until this transaction ends.
        PERFORM 1 FROM run WHERE id = NEW.run_id AND verdict = 'publishable' FOR SHARE;
        IF NOT FOUND THEN
            RAISE EXCEPTION 'change_event: run % is not publishable', NEW.run_id
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    RETURN NEW;
END
$$
"""

TRIGGERS = (
    "CREATE TRIGGER change_event_append_only BEFORE UPDATE OR DELETE ON change_event "
    "FOR EACH ROW EXECUTE FUNCTION lawc_append_only()",
    "CREATE TRIGGER change_event_no_truncate BEFORE TRUNCATE ON change_event "
    "FOR EACH STATEMENT EXECUTE FUNCTION lawc_append_only()",
    "CREATE TRIGGER change_event_serialize BEFORE INSERT ON change_event "
    "FOR EACH STATEMENT EXECUTE FUNCTION lawc_change_event_serialize()",
    "CREATE TRIGGER change_event_publishable_run BEFORE INSERT ON change_event "
    "FOR EACH ROW EXECUTE FUNCTION lawc_change_event_requires_publishable_run()",
)
FUNCTIONS = (
    "lawc_append_only",
    "lawc_change_event_serialize",
    "lawc_change_event_requires_publishable_run",
)


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")

    op.create_table(
        "raw_snapshot",
        sa.Column("sha256", sa.Text(), nullable=False),
        sa.Column("blob_key", sa.Text(), nullable=False),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False),
        sa.Column("media_type", sa.Text(), nullable=True),
        _now("created_at"),
        sa.CheckConstraint(f"sha256 {SHA256_HEX}", name=op.f("ck_raw_snapshot_sha256_hex")),
        sa.CheckConstraint("size_bytes >= 0", name=op.f("ck_raw_snapshot_size_not_negative")),
        sa.PrimaryKeyConstraint("sha256", name=op.f("pk_raw_snapshot")),
        sa.UniqueConstraint("blob_key", name=op.f("uq_raw_snapshot_blob_key")),
    )

    op.create_table(
        "source",
        _id(),
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("jurisdiction", sa.Text(), nullable=False),
        _now("created_at"),
        sa.CheckConstraint("key <> ''", name=op.f("ck_source_key_not_empty")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_source")),
        sa.UniqueConstraint("key", name=op.f("uq_source_key")),
    )

    op.create_table(
        "fetch_state",
        sa.Column("source_id", sa.BigInteger(), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column("etag", sa.Text(), nullable=True),
        sa.Column("last_modified", sa.Text(), nullable=True),
        sa.Column("raw_sha256", sa.Text(), nullable=True),
        sa.Column("last_outcome", sa.String(32), nullable=False),
        sa.Column("last_status", sa.Integer(), nullable=True),
        _now("last_fetched_at"),
        _one_of("last_outcome", FETCH_OUTCOMES, "fetch_state"),
        sa.CheckConstraint(
            "last_status IS NULL OR last_status BETWEEN 100 AND 599",
            name=op.f("ck_fetch_state_http_status"),
        ),
        sa.CheckConstraint("url <> ''", name=op.f("ck_fetch_state_url_not_empty")),
        sa.ForeignKeyConstraint(
            ["raw_sha256"], ["raw_snapshot.sha256"], name=op.f("fk_fetch_state_raw_sha256")
        ),
        sa.ForeignKeyConstraint(
            ["source_id"], ["source.id"], name=op.f("fk_fetch_state_source_id")
        ),
        sa.PrimaryKeyConstraint("source_id", "url", name=op.f("pk_fetch_state")),
    )

    op.create_table(
        "run",
        _id(),
        sa.Column("source_id", sa.BigInteger(), nullable=False),
        sa.Column("kind", sa.String(32), server_default="scheduled", nullable=False),
        sa.Column("status", sa.String(32), server_default="running", nullable=False),
        sa.Column("verdict", sa.String(32), nullable=True),
        sa.Column("verdict_reason", sa.Text(), nullable=True),
        _now("started_at"),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("discovered_count", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("fetched_count", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("parsed_count", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("failed_count", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("changed_count", sa.BigInteger(), server_default="0", nullable=False),
        _json("schema_versions"),
        _json("stats"),
        sa.Column("error", sa.Text(), nullable=True),
        _one_of("kind", RUN_KINDS, "run"),
        _one_of("status", RUN_STATUSES, "run"),
        _one_of("verdict", RUN_VERDICTS, "run"),
        sa.CheckConstraint(
            "(status = 'running') = (finished_at IS NULL)", name=op.f("ck_run_finished_when_done")
        ),
        sa.CheckConstraint(
            "discovered_count >= 0 AND fetched_count >= 0 AND parsed_count >= 0 "
            "AND failed_count >= 0 AND changed_count >= 0",
            name=op.f("ck_run_counts_not_negative"),
        ),
        sa.ForeignKeyConstraint(["source_id"], ["source.id"], name=op.f("fk_run_source_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_run")),
    )
    op.create_index(op.f("ix_run_source_id_started_at"), "run", ["source_id", "started_at"])

    op.create_table(
        "work",
        _id(),
        sa.Column("source_id", sa.BigInteger(), nullable=False),
        sa.Column("jurisdiction", sa.Text(), nullable=False),
        sa.Column("native_id", sa.Text(), nullable=False),
        sa.Column("type", sa.Text(), nullable=False),
        _json("source_metadata"),
        _now("created_at"),
        sa.CheckConstraint("native_id <> ''", name=op.f("ck_work_native_id_not_empty")),
        sa.ForeignKeyConstraint(["source_id"], ["source.id"], name=op.f("fk_work_source_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_work")),
        sa.UniqueConstraint("source_id", "native_id", name=op.f("uq_work_source_id_native_id")),
    )
    op.create_index(op.f("ix_work_jurisdiction_type"), "work", ["jurisdiction", "type"])

    op.create_table(
        "identifier_alias",
        _id(),
        sa.Column("work_id", sa.BigInteger(), nullable=False),
        sa.Column("scheme", sa.Text(), nullable=False),
        sa.Column("value", sa.Text(), nullable=False),
        _now("created_at"),
        sa.CheckConstraint(
            "scheme <> '' AND value <> ''", name=op.f("ck_identifier_alias_not_empty")
        ),
        sa.ForeignKeyConstraint(["work_id"], ["work.id"], name=op.f("fk_identifier_alias_work_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_identifier_alias")),
        sa.UniqueConstraint("scheme", "value", name=op.f("uq_identifier_alias_scheme_value")),
    )
    op.create_index(op.f("ix_identifier_alias_value"), "identifier_alias", ["value"])
    op.create_index(op.f("ix_identifier_alias_work_id"), "identifier_alias", ["work_id"])

    op.create_table(
        "expression",
        _id(),
        sa.Column("work_id", sa.BigInteger(), nullable=False),
        sa.Column("native_id", sa.Text(), nullable=True),
        sa.Column("language", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=True),
        sa.Column("valid_from", sa.Date(), nullable=False),
        sa.Column("valid_to", sa.Date(), nullable=True),
        sa.Column("efficacy_from", sa.Date(), nullable=True),
        sa.Column("efficacy_to", sa.Date(), nullable=True),
        sa.Column("published_on", sa.Date(), nullable=True),
        sa.Column("gazette_ref", sa.Text(), nullable=True),
        _now("observed_at"),
        sa.Column("source_declared", sa.Boolean(), nullable=False),
        sa.Column("authoritative", sa.Boolean(), nullable=False),
        sa.Column("authentic_url", sa.Text(), nullable=True),
        sa.Column("source_url", sa.Text(), nullable=False),
        sa.Column("retrieved_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("raw_sha256", sa.Text(), nullable=False),
        sa.Column("source_format", sa.Text(), nullable=False),
        sa.Column("schema_version", sa.Text(), nullable=True),
        sa.Column("run_id", sa.BigInteger(), nullable=True),
        _json("source_metadata"),
        _now("updated_at"),
        sa.CheckConstraint(f"language {LANGUAGE_CODE}", name=op.f("ck_expression_language_code")),
        sa.CheckConstraint(
            "valid_to IS NULL OR valid_to > valid_from",
            name=op.f("ck_expression_validity_ends_after_start"),
        ),
        sa.CheckConstraint(
            "efficacy_to IS NULL OR efficacy_to > COALESCE(efficacy_from, valid_from)",
            name=op.f("ck_expression_efficacy_ends_after_start"),
        ),
        sa.ForeignKeyConstraint(
            ["raw_sha256"], ["raw_snapshot.sha256"], name=op.f("fk_expression_raw_sha256")
        ),
        sa.ForeignKeyConstraint(["run_id"], ["run.id"], name=op.f("fk_expression_run_id")),
        sa.ForeignKeyConstraint(["work_id"], ["work.id"], name=op.f("fk_expression_work_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_expression")),
        sa.UniqueConstraint(
            "id", "work_id", "language", name=op.f("uq_expression_id_work_id_language")
        ),
        sa.UniqueConstraint(
            "work_id",
            "language",
            "native_id",
            name=op.f("uq_expression_work_id_language_native_id"),
        ),
    )
    op.create_index(op.f("ix_expression_raw_sha256"), "expression", ["raw_sha256"])
    op.create_index(op.f("ix_expression_run_id"), "expression", ["run_id"])
    op.create_index(
        op.f("ix_expression_work_id_language_valid_from"),
        "expression",
        ["work_id", "language", "valid_from"],
    )

    op.create_table(
        "provision",
        _id(),
        sa.Column("work_id", sa.BigInteger(), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        _now("created_at"),
        sa.CheckConstraint("path <> ''", name=op.f("ck_provision_path_not_empty")),
        sa.ForeignKeyConstraint(["work_id"], ["work.id"], name=op.f("fk_provision_work_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_provision")),
        sa.UniqueConstraint("id", "work_id", name=op.f("uq_provision_id_work_id")),
        sa.UniqueConstraint("work_id", "path", name=op.f("uq_provision_work_id_path")),
    )

    op.create_table(
        "provision_version",
        _id(),
        sa.Column("provision_id", sa.BigInteger(), nullable=False),
        sa.Column("language", sa.Text(), nullable=False),
        sa.Column("text_sha256", sa.Text(), nullable=False),
        sa.Column("number", sa.Text(), nullable=True),
        sa.Column("heading", sa.Text(), nullable=True),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("predecessor_id", sa.BigInteger(), nullable=True),
        sa.Column("search_config", postgresql.REGCONFIG(), nullable=False),
        sa.Column(
            "text_search",
            postgresql.TSVECTOR(),
            sa.Computed(
                "setweight(to_tsvector(search_config, coalesce(heading, '')), 'A') || "
                "setweight(to_tsvector(search_config, text), 'B')",
                persisted=True,
            ),
            nullable=False,
        ),
        sa.Column("run_id", sa.BigInteger(), nullable=True),
        _now("created_at"),
        sa.CheckConstraint(
            f"language {LANGUAGE_CODE}", name=op.f("ck_provision_version_language_code")
        ),
        sa.CheckConstraint(
            f"text_sha256 {SHA256_HEX}", name=op.f("ck_provision_version_text_sha256_hex")
        ),
        sa.CheckConstraint(
            "predecessor_id <> id", name=op.f("ck_provision_version_not_own_predecessor")
        ),
        sa.ForeignKeyConstraint(
            ["predecessor_id"],
            ["provision_version.id"],
            name=op.f("fk_provision_version_predecessor_id"),
        ),
        sa.ForeignKeyConstraint(
            ["provision_id"], ["provision.id"], name=op.f("fk_provision_version_provision_id")
        ),
        sa.ForeignKeyConstraint(["run_id"], ["run.id"], name=op.f("fk_provision_version_run_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_provision_version")),
        sa.UniqueConstraint(
            "id",
            "provision_id",
            "language",
            name=op.f("uq_provision_version_id_provision_id_language"),
        ),
        sa.UniqueConstraint(
            "provision_id",
            "language",
            "text_sha256",
            name=op.f("uq_provision_version_provision_id_language_text_sha256"),
        ),
    )
    op.create_index(
        op.f("ix_provision_version_predecessor_id"), "provision_version", ["predecessor_id"]
    )
    op.create_index(
        op.f("ix_provision_version_text_search"),
        "provision_version",
        ["text_search"],
        postgresql_using="gin",
    )

    op.create_table(
        "expression_provision",
        sa.Column("expression_id", sa.BigInteger(), nullable=False),
        sa.Column("provision_id", sa.BigInteger(), nullable=False),
        sa.Column("provision_version_id", sa.BigInteger(), nullable=False),
        sa.Column("work_id", sa.BigInteger(), nullable=False),
        sa.Column("language", sa.Text(), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.CheckConstraint(
            "ordinal >= 0", name=op.f("ck_expression_provision_ordinal_not_negative")
        ),
        sa.ForeignKeyConstraint(
            ["expression_id", "work_id", "language"],
            ["expression.id", "expression.work_id", "expression.language"],
            name="fk_expression_provision_expression",
        ),
        sa.ForeignKeyConstraint(
            ["provision_id", "work_id"],
            ["provision.id", "provision.work_id"],
            name="fk_expression_provision_provision",
        ),
        sa.ForeignKeyConstraint(
            ["provision_version_id", "provision_id", "language"],
            [
                "provision_version.id",
                "provision_version.provision_id",
                "provision_version.language",
            ],
            name="fk_expression_provision_provision_version",
        ),
        sa.PrimaryKeyConstraint(
            "expression_id", "provision_id", name=op.f("pk_expression_provision")
        ),
        sa.UniqueConstraint(
            "expression_id",
            "ordinal",
            deferrable=True,
            initially="DEFERRED",
            name=op.f("uq_expression_provision_expression_id_ordinal"),
        ),
    )
    op.create_index(
        op.f("ix_expression_provision_provision_version_id"),
        "expression_provision",
        ["provision_version_id"],
    )

    op.create_table(
        "unapplied_effect",
        _id(),
        sa.Column("work_id", sa.BigInteger(), nullable=False),
        sa.Column("expression_id", sa.BigInteger(), nullable=True),
        sa.Column("affecting_ref", sa.Text(), nullable=False),
        sa.Column("affected_provisions", sa.Text(), nullable=True),
        sa.Column("effect_type", sa.Text(), nullable=True),
        sa.Column("in_force_on", sa.Date(), nullable=True),
        sa.Column("requires_applied", sa.Boolean(), nullable=True),
        _json("details"),
        _now("observed_at"),
        sa.ForeignKeyConstraint(
            ["expression_id"], ["expression.id"], name=op.f("fk_unapplied_effect_expression_id")
        ),
        sa.ForeignKeyConstraint(["work_id"], ["work.id"], name=op.f("fk_unapplied_effect_work_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_unapplied_effect")),
    )
    op.create_index(op.f("ix_unapplied_effect_work_id"), "unapplied_effect", ["work_id"])

    op.create_table(
        "tombstone",
        _id(),
        sa.Column("work_id", sa.BigInteger(), nullable=True),
        sa.Column("expression_id", sa.BigInteger(), nullable=True),
        sa.Column("reason", sa.String(32), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("run_id", sa.BigInteger(), nullable=True),
        _now("withdrawn_at"),
        _one_of("reason", TOMBSTONE_REASONS, "tombstone"),
        sa.CheckConstraint(
            "num_nonnulls(work_id, expression_id) = 1", name=op.f("ck_tombstone_one_target")
        ),
        sa.ForeignKeyConstraint(
            ["expression_id"], ["expression.id"], name=op.f("fk_tombstone_expression_id")
        ),
        sa.ForeignKeyConstraint(["run_id"], ["run.id"], name=op.f("fk_tombstone_run_id")),
        sa.ForeignKeyConstraint(["work_id"], ["work.id"], name=op.f("fk_tombstone_work_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tombstone")),
        sa.UniqueConstraint("expression_id", name=op.f("uq_tombstone_expression_id")),
        sa.UniqueConstraint("work_id", name=op.f("uq_tombstone_work_id")),
    )

    op.create_table(
        "change_event",
        _id(),
        sa.Column("kind", sa.String(32), nullable=False),
        sa.Column("work_id", sa.BigInteger(), nullable=False),
        sa.Column("expression_id", sa.BigInteger(), nullable=True),
        sa.Column("previous_expression_id", sa.BigInteger(), nullable=True),
        sa.Column("provision_id", sa.BigInteger(), nullable=True),
        sa.Column("provision_version_id", sa.BigInteger(), nullable=True),
        sa.Column("previous_provision_version_id", sa.BigInteger(), nullable=True),
        sa.Column("run_id", sa.BigInteger(), nullable=True),
        _json("details"),
        _now("recorded_at"),
        _one_of("kind", CHANGE_KINDS, "change_event"),
        sa.CheckConstraint(
            "provision_version_id IS NULL "
            "OR provision_version_id IS DISTINCT FROM previous_provision_version_id",
            name=op.f("ck_change_event_versions_differ"),
        ),
        sa.CheckConstraint(
            "kind <> 'withdrawn' OR (provision_id IS NULL AND provision_version_id IS NULL "
            "AND previous_provision_version_id IS NULL)",
            name=op.f("ck_change_event_withdrawn_has_no_text"),
        ),
        sa.ForeignKeyConstraint(
            ["expression_id"], ["expression.id"], name=op.f("fk_change_event_expression_id")
        ),
        sa.ForeignKeyConstraint(
            ["previous_expression_id"],
            ["expression.id"],
            name=op.f("fk_change_event_previous_expression_id"),
        ),
        sa.ForeignKeyConstraint(
            ["provision_id"], ["provision.id"], name=op.f("fk_change_event_provision_id")
        ),
        sa.ForeignKeyConstraint(
            ["provision_version_id"],
            ["provision_version.id"],
            name=op.f("fk_change_event_provision_version_id"),
        ),
        sa.ForeignKeyConstraint(
            ["previous_provision_version_id"],
            ["provision_version.id"],
            name=op.f("fk_change_event_previous_provision_version_id"),
        ),
        sa.ForeignKeyConstraint(["run_id"], ["run.id"], name=op.f("fk_change_event_run_id")),
        sa.ForeignKeyConstraint(["work_id"], ["work.id"], name=op.f("fk_change_event_work_id")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_change_event")),
    )
    op.create_index(op.f("ix_change_event_work_id_id"), "change_event", ["work_id", "id"])

    for function in (APPEND_ONLY, SERIALIZE, REQUIRES_PUBLISHABLE_RUN):
        op.execute(function)
    for trigger in TRIGGERS:
        op.execute(trigger)


def downgrade() -> None:
    # Dropping a table drops its indexes, constraints and triggers with it.
    for table in (
        "change_event",
        "tombstone",
        "unapplied_effect",
        "expression_provision",
        "provision_version",
        "provision",
        "expression",
        "identifier_alias",
        "work",
        "run",
        "fetch_state",
        "source",
        "raw_snapshot",
    ):
        op.drop_table(table)
    for function in FUNCTIONS:
        op.execute(f"DROP FUNCTION {function}()")
    op.execute("DROP EXTENSION IF EXISTS vector")

# Collector framework, runs and scheduling (W5)

> Purpose
>
> Records how W5 was built on 2026-12-14: the collector contract, golden replay, the
> run service, procrastinate scheduling and the `lawc` command. It covers the
> decisions the plan left open. How the result works is in
> [the collector framework](../docs/collectors.md).

## 1. procrastinate fits, as ADR-0003 assumed

procrastinate 3.12.0 supports Python 3.13 and psycopg 3 with an async connector
(`PsycopgConnector` over `psycopg_pool`), ships type hints, and has the two features
the plan needed: periodic tasks with a cron and timezone, and job `lock`s backed by a
unique index on running jobs. ADR-0003 stands.

- **Its schema is migration 0002, vendored.** procrastinate ships Alembic support as a
  separate revision branch, which would break the one-linear-chain rule. Migration
  0002 instead runs a copy of 3.12.0's `schema.sql`, and a test pins the installed
  version to `QUEUE_SCHEMA_VERSION`, so an upgrade cannot slip in without a migration.
  The downgrade drops triggers and functions before tables: one function returns the
  jobs table's row type, so the table cannot go first.
- **Its tables are not models.** The model-drift test and `alembic revision
  --autogenerate` skip `procrastinate_*` tables through one `include_name` hook, used
  by both `migrations/env.py` and the test.

## 2. Two locks per source

procrastinate's job lock (`lawc.run:<key>`, also the queueing lock) stops a second
worker from starting a queued run of a busy source, and keeps at most one waiting. It
cannot see a `lawc run` started by hand, so `run_source` also holds a Postgres advisory
lock for the whole run, on its own autocommit connection. Postgres drops it with the
connection, so a crashed worker cannot leave a source locked, and the next run marks
the crashed run's row `failed` with `abandoned`. Tests prove both on real Postgres,
including killing the lock holder's backend.

## 3. What a run's status means

`status` says whether the run completed: `succeeded` if discovery finished, even with
failed documents; `failed` if discovery broke off; `cancelled` if the process stopped.
Whether a run was healthy is the verdict, which W10 sets; W5 leaves it NULL. Failures
per document go into `run.stats` by stage (`fetch`, `host_not_allowed`,
`hash_mismatch`, `parse`, `invalid_document`) with the first 50 listed, and so do
blank counts for the required fields, so W10 has its inputs without reparsing.

Schema drift (F15) is counted, not fatal: `run.schema_versions` counts every declared
version, even for files that failed to parse, and versions missing from `source.toml`
go to `stats.schema_drift`, a warning and a Prometheus counter.

## 4. Replay compares values, and refuses impure parsers

The replay compares the parsed document with the expected JSON field by field and
names the path (`provisions[0].text: expected ..., got ...`), with a diff for long
texts. During `parse`, an audit hook refuses sockets and subprocesses and the clock is
hidden in the collector's modules. A violation fails the case even if the parser
caught the error. The guard is a test aid, not a sandbox: it catches mistakes, not
malice. The repair sandbox (W11) is where untrusted code is contained.

## 5. Smaller decisions

- **The toy source lives in `tests/`**, not in the package, so the worker can never
  schedule it. The template in `collectors/_template` is real code that passes the
  contract suite and is driven end to end in a test, so `lawc new-source` starts from
  something that runs.
- **The contract checks are in `lawc.collectors.contract`**, not in a test helper:
  test directories are not packages here, and mypy cannot follow an import between
  them.
- **A race on `raw_snapshot` showed up as a flaky test.** Two sources fetching the
  same new bytes at once collided on the `blob_key` unique key, which the insert's
  `ON CONFLICT (sha256)` did not cover. The insert now ignores a conflict on any key,
  and a test races four writers over fifty new hashes.
- **The worker waits for the migrations.** `make up` starts it before `make migrate`
  on a fresh volume. Instead of crash-looping, it serves `/metrics` and logs that the
  queue's tables are missing until they appear.
- **`lawc` is the entry point**, `python -m lawc` calls it, and `roles.py` keeps only
  the placeholder API. The Dockerfile and Compose did not change.

## 6. Left for later units

- W6 implements `DocumentSink` to write expressions, provisions and tombstones. A run
  has no link table to the raw snapshots it fetched; W6 or W10 may want one.
- Fetching within a run is sequential; the fetch layer's per-host concurrency is
  unused until a source needs the speed.
- procrastinate defers a missed periodic run at most 10 minutes late, so a worker
  down at 03:00 skips that day's run until the next one. W10's missing-run check
  should catch it.

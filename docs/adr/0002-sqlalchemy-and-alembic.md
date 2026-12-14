# ADR-0002: SQLAlchemy 2 and Alembic on psycopg 3 for database access

**Status:** Accepted. **Date:** 2026-12-14. **Deciders:** the owner.

> Purpose
>
> Records how law-collector's code talks to Postgres and how the schema changes over time.

## 1. Context

Postgres holds the metadata, versions, provisions, run records, change events, the job queue ([ADR-0003](0003-procrastinate-job-queue.md)) and the full-text search index. The schema will change often during M1, and it must keep changing safely once production data exists. The version schema is the costliest part to change later ([ADR-0006](0006-document-model-four-date-kinds.md)).

## 2. Decision

- **SQLAlchemy 2, in async mode,** maps tables to Python classes and builds the SQL. The API and the workers share one set of models.
- **Alembic** manages migrations. Each schema change is a versioned script with an upgrade and a downgrade step. Alembic can draft a script from a change to the models (autogenerate), and a person reviews it before it merges.
- **psycopg 3** is the Postgres driver. It supports async, and procrastinate uses it too.

## 3. Consequences

- CI runs `alembic upgrade head` and `alembic downgrade base` against a real Postgres, so a migration that cannot be undone fails before it merges.
- Alembic needs one linear chain of migrations. Units that add migrations (W3, W13, W15, W17 in the M1 plan) are built one after another, never in parallel.
- Async code runs end to end, from the FastAPI request to the database.

## 4. Alternatives considered

- **Hand-written SQL migration files.** Workable and simpler. Alembic's autogenerate and its tested downgrade paths are worth one more dependency.

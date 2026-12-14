"""Postgres access: SQLAlchemy models, the async session factory and the read repository.

- `lawc.db.models`: the tables (docs/data-model.md describes them).
- `lawc.db.session`: an async engine and session factory from `Settings.database_url`.
- `lawc.db.repository`: the read paths client-facing code uses; each one leaves out
  tombstoned works and expressions.
- `lawc.db.search`: the Postgres text-search configuration for a language.

Migrations live in `migrations/` at the repository root (Alembic; `make migrate`).
"""

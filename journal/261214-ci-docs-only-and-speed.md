# CI: one required check, docs-only fast path, faster legs

> Purpose
>
> Records the owner's CI decisions of 2026-12-14 and what changed to meet them.

## 1. Decisions

- `ci-ok` is the one required status check on `main`, set in branch protection (admins included, no force pushes). `docs-ok` reports but does not block.
- A docs-only change must not run the code CI, on GitHub or locally.
- CI runs as parallel as it can.

## 2. What changed

- `scripts/change_scope.py` says `docs` or `code` for a change. Docs means `docs/`, `journal/`, root `*.md` and `lychee.toml`; anything else, and an empty change, is code. `ci.yml`'s new `changes` job and `make check` both ask it.
- `ci.yml` keeps no path filter, because a required check that never reports blocks the PR. The four legs are skipped for a docs-only change, and `ci-ok` accepts `skipped` only then. It fails if `changes` itself fails.
- `release.yml` ignores docs-only pushes. It isn't a required check, so a path filter is safe there.
- Speed:
  - Tests run under pytest-xdist (`make test` uses `-n auto`; `make test-serial` keeps one process). Locally: 23.8 s serial, 13 s parallel.
  - `garage-init` runs on `python:3.13-slim-trixie` instead of building the app image. That build was about 18 s of the 39 s stack start in CI.
  - Postgres and Garage health checks poll every second while starting (`start_interval`).
  - `docker-build` stops exporting the build cache on PRs. The export took about 20 s of the 50 s job; pushes to `main` and `release.yml` still write the cache.

## 3. Found on the way

- `tests/runs/test_run_locking.py` killed every backend holding advisory lock `objid = 1` in **any** database. Each test database numbers its first source 1, so under xdist it killed another worker's run (`AdminShutdown` in `test_an_undeclared_schema_version_is_recorded_as_drift`). It would do the same to a concurrent test run in another checkout. The query is now scoped to the test's own database; three parallel runs in a row passed.

<!-- probe: docs-only change for PR #13; this PR is closed unmerged -->

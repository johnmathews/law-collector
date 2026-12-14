# Schema, fetch layer and the first merge

> Purpose
>
> Records how the first M1 foundations were built on 2026-12-14: W1 and W2 shipped in
> PR #10, then W3 (database schema) and W4 (raw snapshot store and fetch layer) ran in
> parallel. It covers the decisions made during the build that the plan did not settle.

## 1. Shipping W1 and W2

- **The repository went public** at the owner's request, so GitHub Actions minutes are
  free. Before the switch, the history, the tree and issues #1–#9 were scanned for
  secrets, tokens, private addresses and emails, and none were found.
- **Every action is pinned to a commit SHA.** An automated security review flagged
  `release.yml`, which hands a `packages: write` token to third-party actions. Resolving
  the pins showed that `astral-sh/setup-uv@v10` did not exist as a tag: setup-uv
  publishes no major-version tags, so CI would have failed on its first run.
- **A deliberately failing test turned CI red** before the merge, which proved the
  `ci-ok` aggregator fails when a leg fails.
- **CI's `test` job starts Postgres and Garage** from `docker-compose.yml` and sets
  `LAWC_REQUIRE_STACK=1`, so a test that needs either service fails rather than skips.
  `docker compose up --wait` treats a one-shot job's exit as a failure, even exit 0, so
  `garage-init` runs as `docker compose run --rm`.

## 2. W4: the fetch layer uses httpx2

The plan chose httpx. Building the layer showed that httpx2, from httpx's original
author under the Pydantic organisation, is the maintained successor with the same API,
and that FastAPI's test client already requires it. One HTTP stack beats two, so
[ADR-0014](../docs/adr/0014-httpx2-http-client.md) replaces the client choice in
ADR-0005. Tests mock HTTP with `MockTransport`, because respx cannot mock httpx2 yet.
The S3 client is boto3 in a worker thread rather than aiobotocore, which would bring a
second HTTP stack. Garage v2.6.0 ignores `If-None-Match: *` on PUT, so the HEAD before
each write is what keeps snapshots written once.

## 3. W3: the schema decisions

- **`as_of` reads validity dates by default, with half-open intervals.** When several
  expressions cover a date, the latest start wins, then the latest observation. Ranking
  by observation first would let a backfilled 2018 version, observed last, hide the
  2024 one. Dutch versions stay open-ended until a later one closes them (F14), so
  overlaps are normal and there is no exclusion constraint.
- **The database enforces the change feed's rules**, not only the code. Triggers
  reject edits and deletes of `change_event`, reject events from a run that is not
  `publishable` (ADR-0007), and serialise writers so cursor ids appear in commit order
  and a client paging by "after id N" never skips an event.
- **Text lives on `provision_version`, order on `expression_provision`.** Texts are
  deduplicated by hash, so one text belongs to many expressions, and the generated
  search vector can only read its own row.
- **`fetch_state` was added mid-unit.** W4 needs each URL's ETag, Last-Modified and body
  hash between runs for conditional requests, so the first migration holds that table
  rather than a second migration later.
- **A check comparing two clocks was removed.** A rule that a run finishes after it
  starts compared the database's clock with the app's, which drift by milliseconds in
  Docker, so short runs failed it.
- **Migrations ship in the image**, so the home server can run
  `alembic upgrade head` from the same image as the app.

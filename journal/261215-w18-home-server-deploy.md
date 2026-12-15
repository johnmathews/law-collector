# W18a: the home-server deployment, law-collector's half

> Purpose
>
> Records how W18a was built on 2026-12-15: the production Compose file, the worker's
> housekeeping that a long-lived deployment needs, the safer `LAWC_ENV` default and
> the hairpin-NAT guard for webhooks. It covers the decisions the plan did not settle,
> what was left out on purpose, and how sure each conclusion is. The home server's
> repository (the VM role, Traefik, WUD, PBS) is W18's other half.

## 1. Decisions

- **`LAWC_ENV` defaults to `production`.** A deployment that forgets it now refuses
  the local stack's database URL and S3 key instead of quietly running with them. The
  local stack keeps `LAWC_ENV=local` in `.env` (copied from `.env.example` by
  `make up`), and the tests set `LAWC_ENV=test` in `tests/conftest.py`, at import and
  again in each test's clean environment, so session fixtures and xdist workers see it.
  CI's OpenAPI step sets it too.
- **Stalled jobs: retry once, then fail.** procrastinate leaves a killed worker's job
  `doing`, and a run job keeps its `lock`, so that source would never run again. A
  `doing` job without a heartbeat for 300 seconds (30 missed beats), or whose worker
  row is gone, is retried once; the second time it is failed, which still frees the
  lock. Retrying forever would loop on a job that kills its worker. It runs at the
  worker's start and every five minutes. The threshold is about heartbeats: a job that
  runs for hours on a live worker is never touched (tested with a real worker). So a
  killed worker's job is recovered within 5–10 minutes (300 s with no heartbeat, then
  the next 5-minute tick), not at the next worker's start: right after a deploy the old
  worker's last heartbeat is seconds old, so the pass at start finds it only after a
  longer gap, such as a restore from a backup. An earlier draft of the docs promised
  recovery at start, or "five minutes later"; the gate caught it.
- **Housekeeping on `healer-triage`, not `runs`.** `runs` runs one job at a time and
  holds runs for up to an hour, so housekeeping there would wait behind them, and
  recovery would wait behind the very run it is there to recover. Triage shares its
  queue with two short jobs instead.
- **Retention deletes, no migration, in bounded slices.** A batched `DELETE` of
  `staged_item` rows of runs finished over 14 days ago
  (`LAWC_WORKER_STAGED_ITEM_RETENTION_DAYS`), a thousand per transaction. The first
  draft looped until done, which after a backfill (gigabytes of staged JSON) would
  have held the triage queue for as long as it took. Now one job stops after 20
  batches, logs how many items it left, and the job runs hourly, so 480,000 items a day
  at most. It keeps running, held and quarantined runs' rows (release and reprocessing
  need them) and each source's latest publishable run's (the repair agent's evidence).
  Run rows and raw snapshots stay.
- **A deploy is not a stall: a 60-second grace, not 65 minutes.** The first draft gave
  the worker 65 minutes to finish a run of up to an hour, so a deploy during a run
  waited an hour, and webhook deliveries with it. A killed run is safe to rerun: the
  next run closes its `running` row as abandoned, staging is per run, the publish is
  one transaction (a kill mid-publish publishes nothing, tested), the rerun starts from
  the last published run so it covers the lost window, and documents published already
  add nothing (tested). Its cost is time: fetched documents go out as conditional
  requests, but the requests are made again at the source's rate. So the worker now
  gives its jobs `LAWC_WORKER_SHUTDOWN_GRACE_SECONDS` (30), then procrastinate cancels
  them with reason `shutdown`; a run is closed `cancelled` and its job queues the same
  run again as a new job, so the next worker starts it at once and the retry-once rule
  never counts a deploy. Docker's grace is 60 s, so only a worker that cannot stop in
  time is killed and counted. A run longer than any grace (an `eu_cellar` re-ingestion
  of about 20 hours) would restart at every deploy without ever failing; it runs in a
  one-off `docker compose run` container instead, which `up` leaves alone (checked).
- **The last-good gauge is restored at start,** for enabled sources, so the 36-hour
  stale alert also fires for a source that never runs again after a restart.
- **Refused webhook hosts** (`LAWC_WEBHOOK_REFUSED_HOSTS`): names (with subdomains),
  addresses and CIDR ranges of the server itself, checked when a watch is created and
  at each attempt, before and after resolving, even with private targets allowed. The
  guard reads the process settings when its callers pass no list, so the delivery and
  watch code did not change.
- **The Compose file.** Project name `law-collector-prod`, so its volumes never meet
  the local stack's. `migrate` and `garage-init` run on every `up`, before the API and
  the worker. Ports bind to `LAWC_BIND_ADDRESS` only; no address is written in the
  repository. Garage reuses `deploy/garage/garage.toml`: nothing in it is local-only.
- **Two env files.** `.env` fills in the Compose file and no container gets it whole;
  the app gets only its own values plus an optional `lawc.env`. The first draft passed
  `.env` to the app, which gave the worker Garage's admin token and RPC secret.
- **The healer stays off,** pinned to `"false"` in the file; its two images sit in a
  `healer` profile only so `pull` keeps them current.
- **`/metrics` leaves the public port (after the gate review).** The API served it on
  8000, Traefik's upstream, and Cloudflare Access bypasses everyone for the API, so a
  Traefik rule was the only guard. Now `lawc api` (`src/lawc/roles.py`, not the app,
  which another lane edits) wraps the app so `/metrics` and every path under it get the
  API's own 404, and serves the metrics on `LAWC_API_METRICS_PORT` (9102, not the
  worker's 9100 or the local stack's 9101 on a developer's host), published on the LAN
  address only. Every environment gets the 404 but an explicitly local one: the local
  stack publishes on 127.0.0.1 only and its quick check reads `localhost:8100/metrics`,
  and changing that would touch `docker-compose.yml` and `README.md`. Production, the
  tests and a deployment that forgets `LAWC_ENV` (it defaults to production) all 404.
- **More refused webhook hosts.** `LAWC_EXTRA_REFUSED_HOSTS` joins the public hostname
  and the home's address in the Compose file: Grafana's and every other name the tunnel
  serves, or the zone apex. A Cloudflare-proxied name resolves to a public address, so
  only the list stops a webhook coming back in through the tunnel, where it reaches
  Traefik from cloudflared's address; an IP allowlist must not trust that address.
- **A queue worker that stops on its own stops the process.** `asyncio.wait` with
  `FIRST_EXCEPTION` noticed a worker that raised but not one that returned, which left
  its queue unserved while the process looked healthy. With `wait` set, the worker now
  waits for the first to finish; one that returned without a stop asked for raises, so
  Docker restarts the worker. The first version cancelled the other workers a second
  time, which cut procrastinate's graceful stop short: the real SIGTERM test caught a
  worker left registered, and each worker is now cancelled once.

## 2. Not done, on purpose

- **No Docker access for the worker,** so no socket, socket proxy or rootless daemon:
  the healer is off, and how the worker reaches Docker is the owner's decision
  (operations §7). The app image also lacks the `docker` CLI the sandbox needs: a
  Dockerfile change, outside this unit.
- **No webhook key rotation;** replacing the key is documented as what it is.
- **Nothing on the home server:** VM, firewall, Traefik, tunnel, Cloudflare Access,
  WUD labels, PBS jobs, Grafana import and branch protection are owner steps
  (operations §8). Grafana keeps the 36-hour rule; a short test copy is documented.
- **No logical (`pg_dump`) backups:** PBS snapshots the VM, Postgres and Garage at
  the same moment.

## 3. Conclusions, graded

- **Verified:** the production file renders with dummy values, and with a missing
  variable fails naming it; the image built from this branch starts the whole file
  (tmpfs volumes), runs both one-shots, serves `/healthz`, runs the housekeeping jobs
  and stops cleanly on SIGTERM; the worker's environment holds no Garage or Postgres
  secret. The §4 restore commands bring up a copy of a live data directory. `lawc api`
  answered `/metrics` 404 on its app port and 200 on its metrics port. Operations §9's
  `garage status`, `bucket info` and `key list` ran read-only on the local stack's
  Garage v2.6.0, the production image.
- **Verified by tests on Postgres 17:** stalled-job recovery (retry, lock release,
  second failure, live workers left alone even past the threshold, a restarted
  `run_worker` recovering its predecessor's job); a retried run job holds the lock
  alone, closes the dead run, publishes nothing twice, and a kill mid-publish publishes
  nothing; a worker stopped mid-run closes the run and queues it again (manual and
  scheduled runs, a waiting run covering it, a requested abort not requeued);
  retention's kept set, batches and cap; the gauge restore; the refused hosts; and the
  Compose file's promises. After the gate review: the served API's 404 at `/metrics`
  and its metrics port (`tests/test_roles.py`), the refused hosts the Compose file
  builds with any optional part empty, and a queue worker stopping on its own; each
  first seen failing.
- **Measured:** a retention job deleted 5,000 staged rows (about 29 KB of JSON each, a
  291 MB table) in 0.46 s, its remainder count included, on the development machine;
  a capped job of 20,000 rows is a second or two, and seconds on the VM.
- **Likely:** idle memory was about 100 MiB each for the worker, API and Postgres, so
  the 1 GiB and 512 MiB limits leave room; a large backfill was not measured.
- **Unverified:** WUD, PBS file restore, Traefik and Cloudflare were not run; their
  steps follow their documentation.

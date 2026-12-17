# Operations: the home server

**Status:** active. **Last updated:** 2026-12-17. **Last verified:** 2026-12-17 ([the Compose file's tests](../tests/deploy/test_compose_prod.py) and the deployed stack, §10). **Covers:** `deploy/compose.prod.yml`, `deploy/README.md`. **Supersedes:** none.

> Purpose
>
> How law-collector runs on the home server and how to look after it: the first deploy
> and upgrades, migrations, backups and a test restore, rotating keys, stopping a
> source, switching the repair agent on, and the steps only the owner can take. Read it
> before touching the deployment. Garage, the snapshot store, is explained in §9. The
> files are in [`deploy/`](../deploy/README.md).

## 1. What runs where

law-collector has a Proxmox VM of its own. The home server's `law_collector_vm` role
(in the home server's repository) puts [`deploy/compose.prod.yml`](../deploy/compose.prod.yml),
`deploy/garage/` and two env files in one directory on it: `.env` (every variable the
Compose file needs, secrets included) and an optional `lawc.env` (other `LAWC_*`
settings). Their variables are listed in [`deploy/README.md`](../deploy/README.md). Every
command below runs in that directory.

| Service | Runs | Memory limit |
| --- | --- | --- |
| `postgres` | Postgres 17 with pgvector; volume `pgdata` | 1 GiB |
| `garage` | Garage, the raw snapshot store; volumes `garage-meta`, `garage-data` | 512 MiB |
| `garage-init` | once per `up`: node layout, S3 key, bucket ([`init.py`](../deploy/garage/init.py)) | none |
| `migrate` | once per `up`: `alembic upgrade head` from the new image | none |
| `worker` | `lawc worker`: schedules, runs, webhooks, triage, housekeeping | 1 GiB |
| `api` | `lawc api`: the API, `/guides`, `/healthz`; its `/metrics` on a port of its own | 512 MiB |

Three ports are published, all on the VM's LAN address (`LAWC_BIND_ADDRESS`): the API
(8000), which Traefik forwards the public hostname to, and the API's and the worker's
`/metrics` (9102 and 9100), which Prometheus scrapes. The API answers 404 at `/metrics`
on 8000 ([`src/lawc/roles.py`](../src/lawc/roles.py)), so the public hostname shows no
metrics whatever Traefik routes; only the local stack (`LAWC_ENV=local`, published on
127.0.0.1) keeps them there too. Postgres and Garage publish nothing. `LAWC_ENV` is
`production` in the file itself; the setting's default is also `production`, so a
container that lost it would still refuse the local stack's credentials. (The local
stack gets `LAWC_ENV=local` from `.env`, which `make up` copies from `.env.example`.)
The repair agent is off (§7).

**Housekeeping** runs inside the worker, on the `healer-triage` queue: stalled-job
recovery every five minutes, and staged-item retention every hour, at most 20,000 rows
a job (it logs how many it left; a backfill's backlog takes a few hours). The
five-minute job also publishes again, a bounded number of times, a run whose publish
died; `lawc publish <run_id>` does it by hand. Not on `runs`, whose one slot can hold a
run for an hour: recovery must not wait behind the run it is there to recover ([collectors §7](collectors.md#7-scheduling-locking-and-the-job-queue)).

## 2. Deploying and upgrading

**The first deploy,** after the owner steps (§8):

```bash
docker compose -f compose.prod.yml pull
docker compose -f compose.prod.yml up --detach --wait api worker
docker compose -f compose.prod.yml ps --all   # garage-init and migrate: Exited (0)
```

`up` starts Postgres and Garage, runs `garage-init` and `migrate`, and only then starts
the API and the worker. Name `api worker`: `--wait` counts a one-shot's exit as a failure.
Then issue the first API keys (§5) and switch sources on (§6).

**Upgrades.** Each push to `main` publishes `ghcr.io/johnmathews/law-collector:latest`.
Run `migrate` on its own first, and recreate the API and the worker only if it succeeds:

```bash
docker compose -f compose.prod.yml pull
docker compose -f compose.prod.yml run --rm migrate \
  && docker compose -f compose.prod.yml up --detach --wait api worker
```

A plain `up` recreates the API and the worker on the new image before `migrate` runs.
If `migrate` then fails (a bad migration, or settings the new image refuses, such as a
missing `LAWC_WEB_CLIENT_IP_HEADER`), the new containers stay `Created` and the API is
down. Run first, `migrate` fails while the old API and worker are still serving. What's
Up Docker (WUD) watches the image. The home server's deploy script, which WUD triggers,
runs `migrate` on its own before `up` in the same way. The home server's role adds
WUD's labels and that trigger; this repository has none. A trigger that recreates one
container on the new image skips `migrate`.

**The worker's stop.** On SIGTERM the worker takes no new job and gives those in hand
`LAWC_WORKER_SHUTDOWN_GRACE_SECONDS` (30 s; a webhook attempt takes at most 10 s by
default). A run still going is then closed `cancelled` and queued again as a new job,
which the new worker starts at once. So a deploy takes under a minute, and webhooks
pause for no longer. `stop_grace_period` is 60 s; only a worker still alive after that
is killed, and stalled-job recovery retries its run once, within 5–10 minutes (300 s
with no heartbeat, then the next 5-minute tick). The pass at the new worker's start
does not catch it: the killed worker's last heartbeat is only seconds old then.

A rerun is safe: it starts again from the last published run, the publish is one
transaction (a run cut short mid-publish published nothing), and documents published
already add nothing. Documents fetched already go out as conditional requests where the
source gives validators, so a rerun re-downloads little, but it makes the same requests
at the source's request rate: a long run costs its whole duration again.

**Long backfills** (hours, such as an `eu_cellar` re-ingestion of about 20 hours) would
restart at every deploy. Run them in a one-off container, which `up` leaves alone:

```bash
docker compose -f compose.prod.yml run --detach --name lawc-backfill \
  worker backfill <source> --from <DATE> --to <DATE>
docker logs --follow lawc-backfill
```

The source's lock keeps the worker's scheduled runs of that source out meanwhile (they
end `busy`), and a run outside the worker is not triaged, so watch its log.

**Rolling back.** Set `LAWC_IMAGE_TAG=sha-<short sha>` (a tag `release.yml` pushed) in
`.env` and run `up` again. If the newer image added a migration, first downgrade with the
newer image: `docker compose -f compose.prod.yml run --rm migrate downgrade <revision>`.

## 3. Migrations

`migrate` runs `alembic upgrade head` on every `up`; the API and the worker start only
after it exits 0. By hand:

```bash
docker compose -f compose.prod.yml run --rm migrate current   # the database's revision
docker compose -f compose.prod.yml run --rm migrate history   # the image's chain
docker compose -f compose.prod.yml logs migrate               # the last run's output
```

## 4. Backup and restore

**Backup.** Proxmox Backup Server backs up the whole VM on its schedule. The named volumes
(`law-collector-prod_pgdata`, `_garage-meta`, `_garage-data` under
`/var/lib/docker/volumes/`) are on its disk, so one snapshot holds Postgres and Garage
at the same moment: the database never names a raw snapshot the backup lacks. Enable
the QEMU guest agent on the VM so the snapshot freezes the filesystems; without it the
copy is crash-consistent, which Postgres recovers from on start.

**Restore everything:** restore the VM from Proxmox Backup Server, start it, and run
`up --detach --wait api worker`. The worker retries the jobs that were `doing` at the
snapshot: at its start when the backup is more than 300 s old (their worker's last
heartbeat is the snapshot's), otherwise within 5–10 minutes (300 s with no heartbeat,
then the next 5-minute tick). Each source's next run closes a run left `running`.

**Test a backup without touching production.** In Proxmox, the VM's backup, **File
Restore**, download `/var/lib/docker/volumes/law-collector-prod_pgdata/_data` as a tar
(or a zip, then unpack and tar it). On any Docker host, with the archive in `$PWD`:

```bash
docker volume create lawc-restore-check
docker run --rm -v lawc-restore-check:/data -v "$PWD:/from:ro" --entrypoint tar \
  pgvector/pgvector:1.0.0-pg17 -C /data -xf /from/pgdata.tar
docker run -d --name lawc-restore-check \
  -v lawc-restore-check:/var/lib/postgresql/data pgvector/pgvector:1.0.0-pg17
docker exec lawc-restore-check pg_isready      # after a few seconds of crash recovery
docker exec lawc-restore-check psql -U <POSTGRES_USER> -d <POSTGRES_DB> \
  -c "select version_num from alembic_version" -c "select count(*), max(finished_at) from run"
docker rm -f lawc-restore-check && docker volume rm lawc-restore-check
```

The scratch Postgres runs crash recovery and serves the copy; the latest run's time says
how old the backup is.

## 5. Rotating keys

Secrets live in the home server's secret store, which writes `.env` and `lawc.env`.
Change the value there, let it write the file, then `up --detach --wait api worker`.

- **API keys:** `docker compose -f compose.prod.yml exec api python -m lawc keys create
  --owner EMAIL --label TEXT` prints a new key once; hand it over, then `... keys revoke
  PREFIX` for the old one (`keys list` shows prefixes; [api §9](api.md#9-keys-from-the-command-line)).
- **The webhook signing key:** rotation is not built
  ([webhooks §5](webhooks.md#5-signing-keys-and-verifying)). A new key
  (`docker compose -f compose.prod.yml exec api python -m lawc.webhooks keygen`) replaces
  the old at once: every watch shows the new public key, and receivers fail to verify
  until they take it. Tell watch owners first.
- **The Postgres password:** set it in the database (`docker compose -f compose.prod.yml
  exec postgres psql -U <POSTGRES_USER> -d <POSTGRES_DB>`, then `\password <POSTGRES_USER>`),
  then the same value as `POSTGRES_PASSWORD` in `.env`. The image reads that variable
  only when it creates the database.
- **The S3 key:** a new `LAWC_S3_ACCESS_KEY_ID` (`GK` and 24 hex digits) and
  `LAWC_S3_SECRET_ACCESS_KEY` (64 hex digits); `up` makes `garage-init` import and grant
  it. Then delete the old one: `docker compose -f compose.prod.yml exec garage /garage
  key delete --yes <old key id>`. Garage never re-imports an id with another secret, so
  always a new id.
- **Garage's tokens** (`GARAGE_ADMIN_TOKEN`, `GARAGE_METRICS_TOKEN`, `GARAGE_RPC_SECRET`):
  change them in `.env`; `up` restarts Garage.
- **The repair agent's keys** are files, never variables (§7).

## 6. Disabling a source

A source runs on schedule only with `enabled = true` in its `source.toml`. To stop one,
set `enabled = false` in a pull request; once merged, the next image's worker no longer
schedules it, and a run in progress finishes. To stop all collection at once, without a
release: `docker compose -f compose.prod.yml stop worker`. That stops webhook deliveries
too; the API keeps serving. A source that blocks us is never worked around (`CLAUDE.md`).
Switching a source on: [sources §5](sources/README.md#5-launch).

## 7. The repair agent

It is off: `LAWC_HEALER_ENABLED` is `"false"` in the Compose file. Triage still runs and
records incidents, and their alerts fire; no heal job is queued. Switching it on is a
pull request to `deploy/compose.prod.yml` (a test guards every one of these), after:

1. **The `docker` CLI in the image.** The sandbox starts the runner and the egress proxy
   with `docker run`; the app image has no `docker` CLI yet.
2. **Docker daemon access, the owner's decision.** The daemon is root on the VM. The
   choices: the VM's socket mounted into the worker (whoever controls the worker owns
   the VM, which holds nothing else), a socket proxy that allows only the container
   calls the sandbox makes, or a rootless daemon. The Compose file mounts none today.
3. **Keys as files.** The Anthropic key: a file on the VM, its path in
   `LAWC_HEALER_API_KEY_FILE`; the proxy mounts it and the worker never opens it. The
   GitHub App ([repair agent §10.3](repair-agent.md#103-setting-up-the-github-app-the-owner-once)):
   its private key as a file mounted into the worker (a Compose `secrets:` entry), its
   path in `LAWC_HEALER_GITHUB_APP_PRIVATE_KEY_FILE`, and the App and installation ids.
4. **The bundle directory** at the same path in the worker and on the VM (a bind mount
   such as `/srv/law-collector/bundles` on both sides), in `LAWC_HEALER_BUNDLE_DIR`.
5. **The images:** `docker compose -f compose.prod.yml --profile healer pull` fetches the
   runner and the egress proxy; `docker run` would not refresh a stale `latest`.
6. **Then** set `LAWC_HEALER_ENABLED: "true"` in the Compose file and the other
   `LAWC_HEALER_*` settings in `lawc.env` ([repair agent §8](repair-agent.md#8-settings-and-operation)).

A deploy cuts a running session short after the worker's 30-second grace: its
containers are removed, and the incident goes to `unhealed` once its session counts as
lost (twice the session timeout). So deploy while no session runs.

To switch it off again, set it back to `"false"` and run `up`.

## 8. Owner steps

Only the owner can do these; nothing in this repository does them.

- **The public hostname.** Choose it and set `LAWC_PUBLIC_HOSTNAME` in `.env`. It is the
  host clients call, and the Compose file refuses it as a webhook target. Set
  `LAWC_HOME_PUBLIC_IP` too when the home's address is fixed, and list every other
  hostname the tunnel and Traefik serve (Grafana's and the rest) in
  `LAWC_EXTRA_REFUSED_HOSTS`, comma-separated, or just the zone apex, which covers every
  name under it. A Cloudflare-proxied name resolves to Cloudflare's public addresses, so
  the address check lets it through, and a webhook to it would come back in through the
  tunnel ([webhooks §6](webhooks.md#6-requests-only-to-the-public-internet)). The apex
  also refuses receivers anywhere else under it.
- **Traefik and the tunnel.** Route the hostname through the Cloudflare Tunnel to
  `http://<VM LAN address>:8000`, with a rate-limit middleware (the API has no burst
  limit of its own). The API answers 404 at `/metrics` there (§1); never route a
  hostname to the metrics ports. Everything the tunnel carries, a hairpinned webhook
  included, reaches Traefik from cloudflared's address, so a Traefik IP allowlist must
  not trust that address as local: it would let the internet in.
- **The web app's client address.** Set `LAWC_WEB_CLIENT_IP_HEADER=CF-Connecting-IP` in
  the home-server role's `lawc` environment (`lawc.env`), and only there, behind the
  tunnel, where every request carries that header from Cloudflare. Without it, every
  process that reads the settings refuses to start in production, because sign-in
  throttling would count every client as the tunnel's one address
  ([web app §6](web-app.md#6-sign-in-throttling)). `migrate` names the setting in its
  log (`docker compose -f compose.prod.yml logs migrate`). An upgrade that runs
  `migrate` first (§2, as the home server's deploy script does) stops there, and the old
  API keeps serving. A plain `up` recreates the API and the worker first, so the API
  stays down until the header is set.
- **Cloudflare Access.** In Cloudflare Zero Trust, give the API hostname's Access
  application a **Bypass** policy for everyone, by hand: API clients send a key, not a
  browser login.
- **Secrets as files.** The secret store writes `.env` and `lawc.env` (mode 0600) and the
  agent's key files. Generate them once: `openssl rand -hex 32` for each Garage secret
  and token, `openssl rand -hex 24` for `POSTGRES_PASSWORD`, `GK` plus
  `openssl rand -hex 12` and `openssl rand -hex 32` for the S3 key, and
  `docker run --rm --entrypoint python ghcr.io/johnmathews/law-collector:latest -m lawc.webhooks keygen`
  for the signing key.
- **The firewall.** The VM may reach the internet and its gateway's DNS, not the home
  network; Traefik may reach port 8000 and Prometheus the two metrics ports
  ([webhooks §6](webhooks.md#6-requests-only-to-the-public-internet)).
- **Prometheus** scrapes two targets: `<VM LAN address>:9102/metrics` (the API) and
  `<VM LAN address>:9100/metrics` (the worker). Port 8000 answers 404 there.
- **Grafana.** Load `deploy/grafana/dashboards/` and `deploy/grafana/alerts/` through
  file provisioning, and check that Prometheus's uid is `cethp6u3gnwg0b`
  ([health §8](health.md#8-grafana-dashboard-and-alert-rules)). To see the stale alert
  fire without waiting 36 hours, test it on a temporary copy of the rule, as health §8
  describes; never ship a shorter threshold.
- **Branch protection on `main`.** One approving review, with a bypass for repository
  admins, and `ci-ok` required for everyone. GitHub applies a ruleset's bypass to all
  its rules, so use two rulesets: `ci-ok` with no bypass, and the review with the admin
  bypass. The healer's GitHub App bypasses neither.

## 9. Garage in one page

Garage is the S3-compatible object store that holds the raw snapshots: every file a
source served, exactly as served, under the SHA-256 of its bytes, written once
([ADR-0004](adr/0004-garage-raw-snapshots.md)). The API and the worker reach it through
the S3 API only; everything else is in Postgres. Its configuration is
[`deploy/garage/garage.toml`](../deploy/garage/garage.toml), the same file as the local
stack's. It has three ports, none published outside the Compose network:

| Port | Serves | Used by |
| --- | --- | --- |
| 3900 | the S3 API | the API and the worker (`http://garage:3900`) |
| 3901 | RPC between Garage nodes | the `garage` command inside the container |
| 3903 | the admin API | `garage-init` |

**`garage-init`** ([`init.py`](../deploy/garage/init.py)) runs on every `up` and
changes only what is missing: it gives the node its place in the layout (zone `dc1`,
capacity 10 GiB) and applies it, waits until Garage reports healthy, imports the app's
S3 key from `.env` under the name `lawc-local`, creates the bucket (`lawc-raw`), and
lets the key read, write and own it.

**Is it healthy?** The image has no shell, so call its binary directly:

```bash
docker compose -f compose.prod.yml exec garage /garage status               # HEALTHY NODES: one, zone dc1
docker compose -f compose.prod.yml exec garage /garage bucket info lawc-raw  # size, objects, the key with RWO
docker compose -f compose.prod.yml exec garage /garage key list             # the app's key, lawc-local
```

**When `garage-init` exits non-zero,** the API and the worker do not start: both wait
for it to exit 0, and `up --wait` reports the failure. Its last log line says why
(`docker compose -f compose.prod.yml logs garage-init`):

- *key ... exists in Garage with a different secret:* `.env` holds a new secret for an
  old key id. Put the original secret back, or rotate to a new id (§5).
- *did not answer* or *did not report healthy:* Garage is not up, or refuses
  `garage-init`'s `GARAGE_ADMIN_TOKEN` (`init.py` waits for a 200, so a refused token
  looks the same). Read `docker compose -f compose.prod.yml logs garage`, run
  `/garage status` as above, and check that `garage` was recreated after the token last
  changed in `.env` (`up` does it).
- *returned* and a status: a later step was refused; the message carries Garage's
  answer.

Then run `up --detach --wait api worker` again: `garage-init` is safe to repeat.

**One node, one copy.** `replication_factor = 1`: Garage keeps a single copy of each
snapshot, so the VM's backup (§4) is the only other copy
([ADR-0004 §3](adr/0004-garage-raw-snapshots.md#3-consequences)). Lose `garage-data`
without a backup and the evidence the API cites (each document's SHA-256) is gone,
while Postgres still names it.

## 10. Verification

On 2026-12-17, `tests/deploy/test_compose_prod.py` (25 tests in `tests/deploy`) checks
the Compose file's promises (production, the healer off, no Docker socket, no secret
written inline, ports on the LAN address only, grace periods, the healer images in their
profile), and CI's `docker-build` job validates the file with dummy values. On
2026-12-17 the deployed stack on the home server, just rolled by WUD to image revision
`3fba0a1`, showed `garage-init` and `migrate` exited 0, the API and the worker healthy,
`/healthz` 200 from inside the API container, both housekeeping tasks registered in the
worker's log, `LAWC_WEB_CLIENT_IP_HEADER` set for the API, and no Garage or Postgres
server secret in the worker's environment (variable names only were read). A smoke run
on the development machine on 2026-12-15, with dummy secrets and tmpfs instead of
volumes, also saw a clean SIGTERM stop; that was not repeated. A real procrastinate
worker stopped mid-run in `tests/runs/test_stalled_jobs.py` closes the run, queues it
again and leaves nothing for stalled-job recovery. The restore commands of §4
ran against a copy of a live data directory. `tests/test_roles.py` checks that the
served API answers 404 at `/metrics` outside the local stack and serves its metrics on
`LAWC_API_METRICS_PORT`; `lawc api` started on the development machine answered
`/healthz` 200, `/metrics` 404 on its app port and 200 on its metrics port, and stopped
cleanly. §9's three `garage` commands ran read-only against the local stack's Garage
v2.6.0, the production image. The steps on the VM, WUD, PBS, Traefik and Cloudflare are
the owner's and were not run.

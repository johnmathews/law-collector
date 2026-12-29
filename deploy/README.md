# deploy/

Files for running law-collector outside the local stack. How to deploy, back up, restore
and rotate keys: [docs/operations.md](../docs/operations.md).

| Path | What it is |
| --- | --- |
| `compose.prod.yml` | the home server's Compose file: Postgres, Garage, `garage-init`, `migrate`, `worker`, `api`; the repair agent's images only under the `healer` profile. The home server mounts a disk of its own over the `pgdata` volume ([operations §10.6](../docs/operations.md#106-the-vms-two-disks)); nothing in this file shows it |
| `garage/garage.toml` | Garage's single-node configuration, shared by the local stack and the home server; its secrets come from the environment. `data_fsync` syncs each block before a PUT succeeds: on the home server the blocks are on a NAS share ([operations §10](../docs/operations.md#10-garages-blocks-on-the-nas-and-the-vms-disk)) |
| `garage/init.py` | the one-shot `garage-init`: node layout, S3 key, bucket; idempotent |
| `grafana/` | the dashboards and alert rules, in Grafana's file-provisioning format ([health §8](../docs/health.md#8-grafana-dashboard-and-alert-rules)) |

The local stack is [`docker-compose.yml`](../docker-compose.yml) at the repository root.

## The home server's directory

The home server's `law_collector_vm` role puts `compose.prod.yml`, `garage/` and two env
files in one directory on the VM. Both env files come from the home server's secret
store, mode 0600; never commit them (`.gitignore` ignores `.env` and `.env.*`). The role
also adds What's Up Docker's labels and trigger, which this repository does not hold.

**`.env`** fills in the Compose file; no container receives it whole. Required (an `up`
without one stops and names it):

| Variable | Holds |
| --- | --- |
| `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` | the database's role, password and name |
| `GARAGE_RPC_SECRET` | 64 hex digits (`openssl rand -hex 32`) |
| `GARAGE_ADMIN_TOKEN`, `GARAGE_METRICS_TOKEN` | Garage's admin and metrics tokens |
| `LAWC_S3_ACCESS_KEY_ID`, `LAWC_S3_SECRET_ACCESS_KEY` | the app's S3 key: `GK` and 24 hex digits, and 64 hex digits |
| `LAWC_WEBHOOK_SIGNING_KEY` | the webhook signing key, `whsk_...` (`python -m lawc.webhooks keygen`) |
| `LAWC_PUBLIC_HOSTNAME` | the API's public hostname, chosen by the owner; never a webhook target |
| `LAWC_API_ACCESS_CONTACT` | who to ask for a key or more quota, named in the API's refusals |
| `LAWC_BIND_ADDRESS` | the VM's LAN address: the only address the API and both metrics ports listen on |

Optional:

| Variable | Default | Holds |
| --- | --- | --- |
| `LAWC_IMAGE_TAG` | `latest` | the image tag; `sha-<short sha>` pins one build (a rollback) |
| `LAWC_API_HOST_PORT` | `8000` | the API's port on `LAWC_BIND_ADDRESS`, Traefik's upstream; it answers 404 at `/metrics` |
| `LAWC_API_METRICS_HOST_PORT` | `9102` | the API's `/metrics` port on `LAWC_BIND_ADDRESS`, for Prometheus only |
| `LAWC_WORKER_METRICS_HOST_PORT` | `9100` | the worker's `/metrics` port on `LAWC_BIND_ADDRESS` |
| `LAWC_S3_BUCKET` | `lawc-raw` | the bucket |
| `LAWC_HOME_PUBLIC_IP` | empty | the home's public address, refused as a webhook target too |
| `LAWC_EXTRA_REFUSED_HOSTS` | empty | every other hostname the tunnel and Traefik serve (Grafana's and the rest), comma-separated, or the zone apex, which covers every name under it: refused as webhook targets too, since a Cloudflare-proxied name resolves to a public address ([webhooks §6](../docs/webhooks.md#6-requests-only-to-the-public-internet)) |

**`lawc.env`** holds the other `LAWC_*` settings for the API and the worker. One is
required: `LAWC_WEB_CLIENT_IP_HEADER=CF-Connecting-IP`, the header that carries the
client's address behind the Cloudflare tunnel. Without it (or without `lawc.env` at
all) `migrate` refuses to start, and `docker compose logs migrate` names the missing
setting ([web app §6](../docs/web-app.md#6-sign-in-throttling)). The home server's
deploy script runs `migrate` on its own first, so an upgrade stops there and the old API
keeps serving. A plain `up` recreates the API and the worker before `migrate`, and they
stay `Created`, with the API down ([operations §2](../docs/operations.md#2-deploying-and-upgrading)). The rest are optional,
such as `LAWC_WEBHOOK_CONCURRENCY`, `LAWC_WORKER_STALLED_AFTER_SECONDS` or
`LAWC_WORKER_STAGED_ITEM_RETENTION_DAYS` (3 days by default,
[operations §10.5](../docs/operations.md#105-staging-retention))
([`src/lawc/config.py`](../src/lawc/config.py); `.env.example` lists them with their
defaults). The values the Compose file sets win over it: `LAWC_ENV` (`production`), the
database URL, the S3 endpoint, bucket and key, the signing key, the refused webhook
hosts, the access contact and `LAWC_HEALER_ENABLED` (`false`). Leave `LAWC_API_PORT`,
`LAWC_API_METRICS_PORT` and `LAWC_METRICS_PORT` at their defaults (8000, 9102, 9100):
the Compose file's ports and healthchecks point at those.

Check the files on any machine with Docker, from this directory:

```bash
docker compose -f compose.prod.yml config --quiet
```

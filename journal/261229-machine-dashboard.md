# A dashboard for the machine and the worker

John asked how much storage is used and how much there is, and for CPU, requests a minute, database
connections "and things like that".

**What was there.** Prometheus already had the machine, its containers and the document store. Nothing
measured Postgres or the job queue. Traefik counted our requests, but nearly all of them were the uptime
probe.

**Decisions.**

- A third page, `law-collector-machine.json`. The other two show days; this one shows 24 hours by the
  minute.
- The worker reads Postgres and the queue, as it does for the sources. An exporter for Postgres would be
  one more container and password. The price: no figures while the worker is down, which the page says.
- The API counts every request by part of the site, with the health checks apart.
- `PGAPPNAME` names the connections, set once in the `lawc` command. It reaches procrastinate's too.
- No new alerts: the three disks have theirs.
- John approved a picture before the build: a real Grafana on the live Prometheus, with example figures
  only where the metrics did not exist yet.

**Found on the way.**

- node_exporter on the VM runs in a container of its own network, so its network figures are its own:
  480 bytes a second. The page takes cAdvisor's, which agree with Proxmox.
- Growth has to come from the bytes used. The document store's maximum went from 100 to 250 GiB on
  27 December, so a trend of the free bytes is wrong for days.
- CPU without the wait for disks peaked at 59% in 24 hours, not 72%.
- On 29 December, at the pace of the last 3 days, the document store is full in 9 days and the database's
  disk in 18. The EU backfill is most of that.
- The first version counted the connections of the whole server. Tests that ran side by side saw each
  other's, so it counts those of our database.

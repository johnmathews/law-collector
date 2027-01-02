# Operations: the home server

**Status:** active. **Last updated:** 2027-01-02. **Last verified:** 2027-01-02 ([the deploy tests](../tests/deploy/); §2.5: [the release](../tests/runs/test_batch_release.py); §2.6: [topics](../tests/topics/test_topics_jobs.py); not the deployed stack); 2026-12-28 (§2: [the correction](../tests/collectors/eu_cellar/test_cellar_correct.py)); 2026-12-27 (§4, §10.2, §10.6 to §10.8); the rest 2026-12-21 (the deployed stack and VM, §11). **Covers:** `deploy/compose.prod.yml`, `deploy/compose.agent-gate.yml`, `deploy/garage/garage.toml`, `deploy/README.md`. **Supersedes:** none.

> Purpose
>
> How law-collector runs on the home server and how to look after it: the first deploy
> and upgrades, migrations, backups and a test restore, rotating keys, stopping a
> source, switching the repair agent on, and the steps only the owner can take. Read it
> before touching the deployment. Garage, the snapshot store, is explained in §9, and
> its blocks on the NAS, the VM's disk, staging retention and housekeeping in §10. The files are in
> [`deploy/`](../deploy/README.md).

## 1. What runs where

law-collector has a Proxmox VM of its own. The home server's `law_collector_vm` role
(in the home server's repository) puts [`deploy/compose.prod.yml`](../deploy/compose.prod.yml),
`deploy/garage/` and two env files in one directory on it: `.env` (every variable the
Compose file needs, secrets included) and an optional `lawc.env` (other `LAWC_*`
settings). Their variables are listed in [`deploy/README.md`](../deploy/README.md). Every
command below runs in that directory.

| Service | Runs | Memory limit |
| --- | --- | --- |
| `postgres` | Postgres 17 with pgvector; volume `pgdata`, on a disk of its own (§10.6) | 1 GiB |
| `garage` | Garage, the raw snapshot store; volumes `garage-meta`, `garage-data` (the blocks, on a NAS share, §10) | 512 MiB |
| `garage-init` | once per `up`: node layout, S3 key, bucket ([`init.py`](../deploy/garage/init.py)) | none |
| `migrate` | once per `up`: `alembic upgrade head` from the new image | none |
| `worker` | `lawc worker`: schedules, runs, webhooks, triage, housekeeping, [the daily email](daily-email.md) | 1 GiB |
| `api` | `lawc api`: the API, the public pages at `/`, `/guides`, `/healthz`, `/readyz`; its `/metrics` on a port of its own | 512 MiB |

Three ports are published, all on the VM's LAN address (`LAWC_BIND_ADDRESS`): the API
(8000), which Traefik forwards the public hostname to, and the API's and the worker's
`/metrics` (9102 and 9100), which Prometheus scrapes. The API answers 404 at `/metrics`
on 8000 ([`src/lawc/roles.py`](../src/lawc/roles.py)), so the public hostname shows no
metrics whatever Traefik routes; only the local stack (`LAWC_ENV=local`, published on
127.0.0.1) keeps them there too. Postgres and Garage publish nothing. `LAWC_ENV` is
`production` in the file itself; the setting's default is also `production`, so a
container that lost it would still refuse the local stack's credentials. (The local
stack gets `LAWC_ENV=local` from `.env`, which `make up` copies from `.env.example`.)
The repair agent's
`agent-gate` service (128 MiB) is in a Compose file of its own (§7).

**Housekeeping** runs inside the worker, on the `healer-triage` queue: stalled-job
recovery every five minutes, and staged-item retention every hour, at most 20,000 rows
a job (it logs how many it left; a backfill's backlog takes a few hours; how long items
stay: §10.5). The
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

**Merging and deploying are two steps** ([ADR-0023](adr/0023-deploy-on-request.md)). Each push to
`main` that changes more than docs publishes the three images as `main` and `sha-<short sha>`.
The home server deploys what `latest` names, and the repository variable `AUTO_DEPLOY` decides
who moves that tag:

| `AUTO_DEPLOY` | A merge to `main` | To deploy |
| --- | --- | --- |
| `false`, or not set (`false` since 2027-01-01, while backfills run) | builds the images and deploys nothing | run `deploy.yml` |
| `true` | builds the images and moves `latest` | nothing to do |

To deploy, first see what a deploy would interrupt (on the VM, in the app directory):

```bash
docker compose -f compose.prod.yml exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
select r.id, s.key, r.kind, r.started_at
from run r join source s on s.id = r.source_id
where r.status = 'running' order by r.id;
SQL
```

A run listed there starts again from its beginning if the worker has it. One in a container of its
own ("Long backfills", below) goes on. Then, from any machine with `gh`:

```bash
gh workflow run deploy.yml                  # the newest build of main
gh workflow run deploy.yml -f sha=b487e16   # one commit's build
```

The workflow moves `latest` of all three images to the same commit, which must be on `main`, or
moves nothing when one of them has no build of it. It moves them one after another: if it fails
halfway, run it again. Its summary links to what changed (for an older commit, GitHub's page is
empty until you swap the two commits in its address). A docs-only commit has no build, nor has one
whose release was cancelled because another merge followed at once: the newest build contains both.
Pushover reports whether the home server's deploy worked. A deploy that carries several merges carries
all their migrations, and fixes wait for it too, those of the repair agent included.

**When the deploy carries a change to a deploy file,** the home server refuses the image until its own
copy is the same: nothing restarts, and Pushover names the file. The four files are
`deploy/compose.prod.yml`, `deploy/compose.agent-gate.yml`, `deploy/garage/garage.toml` and
`deploy/garage/init.py`. To see whether one changed:
`git diff <the commit latest names> origin/main -- deploy/`. If so:

1. Change the copy in the home server's `law_collector_vm` role, and do not apply it yet: with the new copy
   the server refuses the old image (home-server repository, `documentation/law-collector.md` §8).
2. Run `deploy.yml`. What's Up Docker may try at once and report a refusal. That is harmless, and it does
   not try that image again.
3. Run `make law-collector` in the home-server repository. It applies the copy and deploys.

Going back to an older image across such a change needs the older copy, in the same order.

To change the switch: `gh variable set AUTO_DEPLOY --body true`. That deploys nothing by itself: the
next merge that changes more than docs does, or `deploy.yml`.

**Upgrades by hand.** Run `migrate` on its own first, and recreate the API and the worker only if it
succeeds:

```bash
docker compose -f compose.prod.yml pull
docker compose -f compose.prod.yml run --rm migrate \
  && docker compose -f compose.prod.yml up --detach --wait api worker
```

A plain `up` recreates the API and the worker on the new image before `migrate` runs.
If `migrate` then fails (a bad migration, or settings the new image refuses, such as a
missing `LAWC_WEB_CLIENT_IP_HEADER`), the new containers stay `Created` and the API is
down. Run first, `migrate` fails while the old API and worker are still serving. What's
Up Docker (WUD) watches the image's `latest`. The home server's deploy script, which WUD triggers,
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

**Long backfills** (hours, such as an `eu_cellar` re-ingestion of about 32 hours, estimated at one
request every 1.5 seconds: [eu_cellar §4.1](sources/eu-cellar.md#41-the-scoped-backfill-w32)) would
restart at every deploy. Run them in a one-off container, which `up` leaves alone:

```bash
docker compose -f compose.prod.yml run --detach --name lawc-backfill \
  worker backfill <source> --from <DATE> --to <DATE>
docker logs --follow lawc-backfill
```

For a few works that a backfill missed, name them in place of the window
([eu_cellar §4.3](sources/eu-cellar.md#43-collecting-named-works-w51)). That run takes
minutes:

```bash
docker compose -f compose.prod.yml run --rm worker \
  backfill eu_cellar --route sparql --works <ID> [<ID> ...]
```

The source's lock keeps the worker's scheduled runs of that source out meanwhile (they
end `busy`). A run outside the worker is not triaged, so no incident follows from it. A held or
rejected one sends a Pushover notification only while it is the latest judged run of an enabled
source ([health §10](health.md#10-known-limits)). So watch its log and its run's verdict.

**A run that goes quiet** may be waiting because the source asked it to. A run waits up
to an hour at a time and three hours in all ([fetch layer §3.3](fetch-layer.md#33-pauses)),
and each wait starts with a warning (`lawc rates` shows the pause too, §2.1):

```bash
docker logs lawc-backfill 2>&1 | grep '"msg": "waiting ' | tail -1
```

Leave it: the run keeps its lock and its staged documents, and goes on by itself. In the
worker, which runs one source at a time, the other sources' queued runs wait too.

`lawc run`, `backfill`, `compare`, `release`, `reparse` and `publish` log JSON lines on stderr at
`LAWC_LOG_LEVEL`, as the worker does; stdout carries only the outcome. The HTTP client's
line for each request is left out: over a long backfill it would rotate every other line
out of the container's log. To see the documents a source's parser refused so far:

```bash
docker logs lawc-backfill 2>&1 | grep -cE 'document failed at (parse|invalid_document|unknown_mark)'
```

**Stopping a backfill.** A backfill that is told to stop while it collects closes its run as
`cancelled` and ends with exit code 143. Four cases end otherwise:

- **Stopped while it published:** the run stays `succeeded` with no verdict, and within five minutes the
  worker's dead-publish sweep publishes what it staged
  ([collectors §7](collectors.md#7-scheduling-locking-and-the-job-queue)).
- **Killed by Docker, without a database, or stopped in the moment that its row was written** at the start
  or the end: the run can still be `running`. When the end could not be confirmed, the log has the command
  with the run's id.
- **Stopped just after it published,** while the search index is tidied: the run is published, and the exit
  code is still 143. `lawc runs cancel` then refuses, because nothing is left to stop.
- **Stopped after a person had cancelled it** with `lawc runs cancel`, which can happen while Postgres is
  away: the run keeps that person's reason, and the exit code is 1.

So always run both commands. The second changes nothing when the run is cancelled already (the first log
line has its `run_id`):

```bash
docker stop -t 60 lawc-backfill
docker compose -f compose.prod.yml exec worker lawc runs cancel <run id> --reason '<why>'
```

`lawc runs cancel` takes the source's run lock, so it refuses (exit 1, nothing changed)
while the run or its publish is still going: wait for the container to stop and try
again. It marks the run `cancelled` with `stats["cancelled"]` (`by`, `reason`, `at`),
which the sweep and `lawc publish` never touch, and refuses a run that already has a
verdict (exit 2). While Postgres is away it says so (exit 1): run it again when the database is back.
A run that waits for Postgres has lost its lock, so it can be cancelled then without being stopped
first. It ends by itself, whatever it meets next, and keeps the reason you gave: nothing judges it or
starts it again, and a stopping worker does not queue it. One moment is not covered: a worker that has to
break off the run in the few milliseconds in which the run's row is closed queues it once more, and the next
worker then collects it as a new run. Its staged items go with the staging retention (§10.5). To collect the
window after all, start the backfill again.

**A run that nobody needs any more.** A held, rejected or refused backfill or correction stays in
[the daily email](daily-email.md) until its work is done and published. Close it when nobody wants that
work, such as a trial or a wrong window:

```bash
docker compose -f compose.prod.yml exec worker lawc runs close <run id> --reason '<why>'
```

It writes `stats["closed"]` (`by`, `reason`, `at`) and changes nothing else: the run keeps its status, verdict
and staged rows, and a held run that was closed can still be released. A run that ended as `failed` without a
verdict can be closed too. It refuses a published run, and one that is `running`, or `succeeded` without a
verdict: `lawc runs cancel` is for those two (exit 2). Like that command it takes the source's run lock (exit 1
while another run goes on). The dashboard no longer shows a closed held run as the source's state. A phone alert
about the run goes on until a later run of the source is judged.

**A backfill that died.** When its container was killed (`docker inspect` says `OOMKilled`),
the VM went down, or the run ended as `failed`, run it again with the files it stored
([collectors §6.3](collectors.md#63-running-a-dead-backfill-again-with-its-files---reuse-run)).
Only new, changed and never-staged documents are downloaded:

```bash
docker compose -f compose.prod.yml run --detach --name lawc-backfill-again \
  worker backfill <source> --route <the same route> --from <DATE> --to <DATE> --reuse-run <run id>
docker logs lawc-backfill-again 2>&1 | grep '"progress: ' | tail -1
```

- **Start no other run of that source first**, not even a re-parse. Any run closes the dead
  one, and the housekeeping deletes its staged documents 3 days later (§10.5). While the
  rerun goes, they are safe.
- **If the rerun dies or fails too**, both runs hold rows. Reuse the run with the most staged
  documents; the other's are not read. A killed run has what is left of its 3 days. The rows
  of a `failed` run stay when its verdict is `quarantined`; when it is `blocked`, they stay
  until 3 days after its portal was opened again (§10.5):

  ```sql
  select run_id, count(*) from staged_item
  where run_id in (<first>, <second>) group by run_id;
  ```

- **A run that failed** (status `failed`): read its `error` first
  (`select verdict, error from run where id = <id>`). A rerun that meets the same fault stops
  at the same place.
- **Verdict `blocked`:** the source refused a request (a bot check, a login page, or a 401, 402
  or 403), and the portal is closed. A rerun stops at once until the owner opens it (§2.1). Never work around
  the block.
- **Disk**: allow 8 GB for 100,000 EU documents, staged and published, on top of what the
  dead run holds. Check the database's disk first (§10.6). The dead run's rows need not go first
  while that leaves 15 GB free.

**Releasing a held run.** `lawc release <run id>` publishes it and heals the source's open
incident, as a publishable worker run does, except while a heal session is investigating it
(then the next publishable run closes it); it prints the incident's key and state, or null.
A release does not heal an incident a newer run opened or joined: that incident stays open,
and the output's `left_open` names the newer failing run. Nor does the release of a run that got too
little ([health §4](health.md#4-did-the-run-get-everything)): it publishes what was collected and does
not show that the fault is solved. `left_open` then says what the run lacked.

It refuses a run that would make more documents of a new source public than its first batch may have, and names the
command that the owner gives first (§2.5).

**Before `lawc release` of a re-parse run** (a run whose `stats.reparse_of` is set, held
by the unverified or hold rule), check that no later run of the source withdrew
anything: `lawc release` and the republish do not repeat the re-parse's withdrawal
check. Every run of the source with a higher id than the re-parse run must be finished
and have `stats.withdrawn` 0, or be `publishable` with `stats.publish.unknown_withdrawals`
0 (the criteria of `refuse_later_runs`,
[collectors §6.1](collectors.md#61-re-parsing-a-runs-failures-lawc-reparse), step 1):

```sql
select id, status, verdict, stats->'withdrawn' as withdrawn,
       stats->'publish'->'unknown_withdrawals' as unknown_withdrawals
from run where source_id = (select source_id from run where id = <run id>)
  and id > <run id> order by id;
```

If any row fails that test, do not release: collect the window again. The same check in
the release itself is a follow-up.

**Re-parsing a backfill's parse failures.** After a parser fix, `lawc reparse <source>
--run <run id>` re-parses what the backfill failed to parse from the raw files already
stored, with no request to the source, as a new run judged and published as any backfill
([collectors §6.1](collectors.md#61-re-parsing-a-runs-failures-lawc-reparse)). It needs
the source's run lock, so it fails (exit 3) while another run of the source goes; start
it once that run has ended. Run it in a one-off container too:

```bash
docker compose -f compose.prod.yml run --rm --name lawc-reparse \
  worker reparse <source> --run <run id>
```

The printed `reparse` block says how many documents paired with a stored file (by the
hash the run recorded, or by the source's key), how many are `missing` or `ambiguous`,
and which discovery answers were stored after the run (`discovery_newer_than_run`). For
nl_op it also counts the `metadata.xml` files read from storage (`companion_served`),
and names those fetched again since the run (`companion_newer_than_run`).

It refuses (exit 2, nothing written) while it could publish something the source
withdrew: when a later run of the source is still running or has no withdrawal count
(wait for it), when a later run withdrew works and was not published with every
withdrawal tombstoned (`publishable` with `unknown_withdrawals` 0), and when the run
itself withdrew works that way. It checks the later runs again under the source's
run lock when it starts reading. Collect the window again instead
([collectors §6.1](collectors.md#61-re-parsing-a-runs-failures-lawc-reparse), step 1).

**A text that differs from its file.** Every run of `eu_cellar` compares its texts with their files a
second time ([health §9](health.md#9-does-our-text-say-the-same-as-the-file)). After the alert:

```bash
docker compose -f compose.prod.yml run --rm --name lawc-check-texts \
  worker check-texts eu_cellar --open
```

In a container of its own, with its own 1 GB: with `exec worker` it would share the memory of a run. It
runs beside the worker and takes the server's memory on top of it, so look at `free -m` first. The name
lets only one go at a time.

It names each text that is not settled, shows what differs and gives the address of the official page, or
the document's number when it has none. Compare the two.

- **Our text is wrong:** the reader needs a fix, and then a correction (below). After its release run the
  command again: it settles every text that is right now.
- **Our text is right**, or the comparison fails and you compared the text by hand:

  ```bash
  docker compose -f compose.prod.yml run --rm --name lawc-check-texts \
    worker check-texts eu_cellar DOCUMENT --right --by WHO --why "HOW IT IS KNOWN"
  ```

  It holds for this file and this text only, and refuses when nothing is open.

After the alert about unknown names, this lists them, each with the first document that has it:

```bash
docker compose -f compose.prod.yml run --rm --name lawc-check-texts \
  worker check-texts eu_cellar --unknown
```

**Correcting published documents (`--expressions`).** After a parser fix, `lawc reparse
<source> --expressions FILE` reads the named published documents again from storage, with no
request to the source ([collectors §6.4](collectors.md#64-correcting-published-documents-lawc-reparse---expressions)).
Mount the list, one document id a line:

```bash
docker compose -f compose.prod.yml run --rm --name lawc-correct \
  -v "$PWD/documents.txt:/documents.txt:ro" \
  worker reparse <source> --expressions /documents.txt
```

1. Run `lawc compare` first if you need it: afterwards it cannot call the documents whose text
   changed `gone`.
2. Try about 40 documents of every kind first, with at most one that the parser refuses: above
   5% the run is quarantined.
3. The run is always held, and the reason says how many documents failed. Compare a sample of
   its staged texts with the published ones, and read `stats.publish` (`corrections`,
   `unchanged`, `stale`) and `stats.corrects` (`unread` names the documents that failed, `kept`
   counts the other fields that read differently and keep their published value). Documents that
   the database refused are named in `stats.failed_snapshots` instead.
4. Release it with `lawc release <run id>`, or leave it: a held run publishes nothing, and its
   staged rows stay until someone deletes them (§10.8). Start no other run of the source in
   between: what that run collects again is newer, and the release leaves it alone. Release
   corrections in the order they ran: after a newer one, an older one is refused.

**Re-reading a quarantined backfill (`--all`).** When a backfill window was quarantined
as a whole (too many parse failures, or schema drift), its good documents never
published either. Once the parser or `source.toml` is fixed and deployed, `lawc reparse
<source> --run <run id> --all` re-reads every document of that window from storage, its
staged documents from their rows and its failures from the stored files, as a new run
judged and published as any backfill
([collectors §6.2](collectors.md#62-re-reading-a-whole-quarantined-run-lawc-reparse---all)).
It sends no request to the source and leaves the quarantined run as it is. Run it in a
one-off container, as above:

```bash
docker compose -f compose.prod.yml run --rm --name lawc-reparse \
  worker reparse <source> --run <run id> --all
```

- It refuses (exit 2, nothing written) a run that is not quarantined, a run with
  parse failures that its `failed_snapshots` does not name completely (a run from before
  W38, or past the 10,000 cap), a run that has lost staged rows, a run that staged or
  recorded any withdrawal, and a run the source refused (any blocked request, whatever
  its verdict: collect the window again once its portal is open, §2.1). Like a re-parse
  without `--all`, it also refuses while any later run of the source is still running
  or has no withdrawal count (wait for it), or withdrew works without being published
  with every withdrawal tombstoned (`publishable`, `unknown_withdrawals` 0). An
  abandoned later run keeps refusing (collect the window again), except for eu_cellar,
  which never withdraws. The message names the run ids and the command that fits instead.
- The documents the run could not fetch, or that failed an integrity check, are not
  re-read but carried: the new run counts them as the quarantined run did
  (`carried_failures` in the printed `reparse` block), so a window quarantined for too
  many fetch failures stays quarantined. Collect such a window again. A quarantined
  run's staged rows stay until someone deletes them (§10.8), so do not delete the rows of
  a run you mean to re-read.
- Run it soon after the fix lands. The staged documents do not depend on timing, but
  the failures are found through the stored discovery answers, and the daily run fetches
  the last days of a recent window again: a failure missing from a newer answer comes
  out `not_rediscovered`, and the run is quarantined again. Then collect that window
  again instead.
- **nl_op before its enabling PR.** Re-read each quarantined nl_op backfill window with
  `--all` **before** the PR that enables nl_op's daily schedule lands: the daily run
  rereads the last two days with the same SRU URLs and would overwrite the stored answers
  the failures need.
- **Re-parse before a source's daily schedule is enabled.** The withdrawal rule blocks
  every re-parse of a source's earlier runs, with or without `--all`, for good, once any
  later run of that source has `unknown_withdrawals` above 0 (or did not finish). Daily
  runs see withdrawals, so enabling a schedule soon closes the door. nl_bwb's earlier windows
  can only be collected again for that reason. nl_op's were re-read before its switch-on (runs
  26 to 29), and so was eu_cellar's run 7 (run 43); eu_cellar never withdraws, so its door stays
  open. The way out for the others is a follow-up: an owner override that names the later run
  ids the owner has checked.
- Measured on the local stack: 3,000 documents in about 73 s, with a peak of about
  120 MB of memory; the memory does not grow with the window (rows are read 500 at a
  time), the time does, roughly linearly.
- **Afterwards**, once the new run has published, the quarantined run's staged rows
  are a housekeeping candidate (§10.8 step 3), and deleting them needs the owner's yes,
  like any held or quarantined run's. A re-parse refused under the lock, or failing
  part-way, ends quarantined and keeps the staged rows it wrote before it stopped. They
  cost disk only, never a publish, and go with the same owner-approved cleanup.

**Rolling back.** Set `LAWC_IMAGE_TAG=sha-<short sha>` (a tag `release.yml` pushed) in
`.env` and run `up` again. When the newer image added no migration, `deploy.yml` with the older
commit's `sha` does the same. If the newer image added a migration, first downgrade with the
newer image: `docker compose -f compose.prod.yml run --rm migrate downgrade <revision>`.
Downgrading `0010` to `0009` turns each pause that a person ended into a note.
Downgrading `0009` to `0008` drops every rate that was set, every closed portal and the record of
the portals' answers. The older image then uses the start rates, and asks a portal that was closed.
Before rolling back past W34 (2026-12-18), release or cancel every held run and let any
running publish finish: an older image cannot read the document references W34 stages
(they carry the manifest's `size`), so it fails on those staged items with
`StagedItemError`. The same holds for the EU's held runs before rolling back past W78 (2026-12-30):
its staged documents name what the EU left out (`unstated`), which an older image refuses.

### 2.1 A portal's request rate

`lawc rates` shows how fast each portal is asked. A change reaches the running jobs, backfill
containers included, within 5 seconds and without a restart
([fetch layer §3.1](fetch-layer.md#31-one-pace-per-host)):

```bash
alias lawc-prod='docker compose -f compose.prod.yml exec worker lawc'
lawc-prod rates
lawc-prod rates show publications.europa.eu
lawc-prod rates set publications.europa.eu 48 --by <who> --why '<why>'
lawc-prod rates close <host> --by <who> --why '<why>'
lawc-prod rates open <host> --rate <N> --by <who> --why '<why>'
lawc-prod rates resume <host> --by <who> --why '<why>'
lawc-prod rates note <host> --by <who> --why '<what the portal said>'
```

```text
portal                                        rate  reached  ceiling  state
publications.europa.eu                          48       47       60  trial: 9.1 of 24 hours, no strain
repository.officiele-overheidspublicaties.nl   120        -      180  held
```

- **Rates are in requests per minute.** `reached` is the average of the last 24 hours'
  busy five-minute slots, so a portal that is asked once a day shows how fast that went.
- **The owner approves every step up.** `set` takes at most 25% above the last rate that held (below
  4 a minute: one request a minute more), and never more than the ceiling in `source.toml`. A higher
  ceiling is a pull request.
- **A step up is a trial.** It holds after 24 hours of collecting without strain. At a sign of strain
  the rate goes back by itself, and `lawc rates` says why
  ([the signs](fetch-layer.md#32-what-slows-a-host-down-or-closes-it)).
- **A message goes out when a trial finishes,** with the answer times before and during it, and the
  command for the next step or the cause. Nothing goes up without that command. While the portal is
  closed there is no message about its trial.
- **After `open`, look at `lawc rates` again ten minutes later.** "Portal closed" ends ten minutes after
  the opening, so a portal that closes again within that time sends no new message.
- **Going down, or back to a rate that held, works at once.**
- **`resume` ends a pause that the portal asked for** ([fetch layer §3.3](fetch-layer.md#33-pauses)).
  Do that only when the portal is known to be back, such as after an answer from its owner. It opens
  no closed portal, and the portal can ask for a pause again. A run that stopped because of the pause
  has to be started again.

**`lawc rates show <host>` compares the rates a portal was asked at,** and then lists its problems and
every change, newest first (`--last N`, 20 by default):

```text
 rate   hours  requests  reached   5xx  no answer  told to wait  refused  half within  95% within
   40    38.0     87900       39     2          1             1        0        0.5 s         1 s
   48     9.2     25900       47     0          0             0        0        0.5 s         1 s
```

- **`hours`** counts the five-minute slots with at least one request, `reached` is the average over them.
  A trial counts only the busy slots, so its hours can be lower.
- **`half within` and `95% within`** are times to the first byte, rounded up to 0.25, 0.5, 1, 2, 5, 10,
  30 or 60 seconds. A rate whose times are clearly longer than those of the rate below it is too fast.
- **A rate that nobody set** belongs to a portal that is slowed: 38 or 24 of a rate of 48, say
  ([fetch layer §3.2](fetch-layer.md#32-what-slows-a-host-down-or-closes-it)).

**The alert "portal closed"** means that a portal answered with a bot check, a login page, or
a 401, 402 or 403, or that somebody closed it. Every process has stopped asking it.

1. Read why: `lawc rates`, and the run's log. After a 401, a 402 or a login page, look at the address in a
   browser: does the portal ask everybody for an account or for payment, or was it a mistake?
2. Do not try again, and do not use another address or a VPN. That would work around the
   protection.
3. The owner decides when to go on, if need be after asking the portal's owner.
4. Open it at a rate that held, or a lower one: `lawc rates open`. Every step up from there is a trial
   again.
5. **Nothing collects yet:** a daily source waits for its next scheduled run, usually the next
   morning. `lawc-prod run <source> --defer` starts it now.
6. Continue a backfill that stopped with `--reuse-run <run id>`. Its staged documents stay while the
   portal is closed and for the staging retention after it opened (§10.5). `nl_op` refuses
   `--reuse-run`, because its fetch reads companion files: start that backfill again without it.

**Ask a portal from the server,** with `exec worker` as above. A laptop cannot see the server's pace,
nor that a portal is closed. There `lawc discover` and `lawc count` warn when they reach no database,
and go on alone. In production they never do. Wrong settings stop them everywhere, and without
`LAWC_ENV` the settings count as production.

**What `lawc rates` does not reach:**

- **A container started on an image from before W61** (migration `0009`). It keeps its own pace beside
  the others, ignores a closed portal and records no bot check. To bring its backfill under
  `lawc rates`, stop the container and continue with `--reuse-run <run id>`.
- **A lower ceiling in a new release.** A container that still runs an older image keeps the old
  ceiling. So set the lower rate with `lawc rates set` too.

**When the log says `could not record that <host> refused a request`,** the worker, a run or a
backfill was stopped while Postgres was away, or the database refused the record, and the other
processes do not know of the refusal. When `lawc rates` does not show the portal as closed, close it by
hand with the command that the line names, with your name in place of `WHO`. A process that was killed
writes no such line. So after an outage look in its log for `refused a request` too.

### 2.2 The versions we do not have

The API names versions that a source lists and lawc does not have
([data model §6](data-model.md#6-change-withdrawal-and-quarantine)). Runs add to that list, and take a version
off it when they store it. So the operator runs this for both routes
(`sparql-consolidated-in-force`, `sparql-acts-in-force`):

- **once**, after the release that brings `0012`: the older failures are not in the list yet;
- **every three months**, and after a release that changes what the reader accepts.

```bash
docker compose -f compose.prod.yml run --rm --name lawc-record worker \
  compare eu_cellar --route sparql-consolidated-in-force --record --dry-run
```

Read the lines `write` and `dropped`, then run it again without `--dry-run`. Exit code `1` with `the
source's counts disagree` is normal: rows are added, none removed
([eu_cellar §4.4](sources/eu-cellar.md#44-comparing-a-list-with-what-is-published-w64)). With `nothing was
written`, run it again another day.

**A `dropped` version** is one the EU does not offer any more. It stays in the list, as the EU also leaves
texts out for a few hours. When a second comparison, at least a week later, still names it, run the
command with `--remove-dropped` and the ids of those documents. Others keep their notice.

It asks the EU about 400
requests (consolidated texts, half an hour) or 1,150 (acts, 75 minutes), and holds the source's run
lock: start it well after the daily run.

### 2.3 A portal's key

Some portals ask for a key ([fetch layer §2.2](fetch-layer.md#22-a-key-for-a-portal)). Only the worker has it, and
the one-off containers started with `run worker`. It is a secret: give it to the secret store, never on a command line.

| Setting | For |
| --- | --- |
| `LAWC_UK_FCA_HANDBOOK_API_KEY` | the FCA Handbook's API |

**The alert "portal key ends soon"** fires from 14 days before the end, and goes on until the worker has a key that
ends later. **A run that says `the key has expired or is refused`** met a 401, and the portal is closed. Both times:

1. Ask the portal for a new key, on the page or at the address where the old one came from.
2. Put it in the secret store, which writes `.env` (not in `lawc.env`: the API reads that file, and the
   worker takes this key from `.env` only), and recreate the worker:
   `docker compose -f compose.prod.yml up --detach --wait worker`. Nothing reads the key again before that.
3. If the portal is closed, open it: `lawc-prod rates open <host> --rate <N> --by <who> --why '<why>'`.
4. Start the run that failed: `lawc-prod run <source> --defer`.

The alert resolves ten minutes after the worker has the new key.

**A run that says `no request went to <host>`** found no usable key: the setting is empty, or its text is no key. It
stopped before its first request, and nothing else is affected. Put the key in the store again, without quotes, then
do steps 2 and 4. The worker says the same in its log when it starts.

**The contact in every request.** `LAWC_FETCH_CONTACT` is the address that the portals see in our User-Agent
([fetch layer §2.3](fetch-layer.md#23-who-we-say-we-are)), where a person answers them. Without it they see the
project's page. A value that is no e-mail or web address is left out too, and the log of each run warns of it.

### 2.4 A source that only keeps copies

A source with `collect_only = true` in its `source.toml` is asked every day and publishes nothing
([collectors §6.6](collectors.md#66-keeping-daily-copies-without-publishing-collect_only)). Clients do not see it
until its copies are read. It is for a portal that gives no earlier text: what changes between two copies is lost.

**Start.** A first copy can take days, and the worker makes one run at a time: there it would have to take turns with the
runs of every other source, up to 90 minutes each. So make it beside the worker, and only then put the source on its schedule:

1. Merge the source with `collect_only = true` and `enabled = false`, and deploy it.
2. Make the first copy in a container of its own, which a deploy leaves alone:

   ```bash
   docker compose -f compose.prod.yml run --detach --name lawc-first-copy worker run <source>
   docker logs --follow lawc-first-copy
   ```

   When it was cut short, remove the container (`docker rm lawc-first-copy`) and give the command again: it goes on from
   what there is, and asks nothing again. Do the same when it ends with `"complete": false`, as after an outage of the
   portal (`"error": "NoAnswerError: ..."`), but on the same day: after midnight add `--reuse-run <its run id>`, or it asks
   everything anew.
3. When it says `"complete": true`, merge `enabled = true` and deploy it. The worker copies the source at each time of its schedule, and
   the dashboard shows it under "Copied, not published".

**The alert "daily copy missed"** says that there is no complete copy for 30 hours. The worker has tried again
by then: three times, or until midnight when each try takes more than about 80 minutes, as at a portal that answers only
its list. It does not come while today's copy takes turns with
the other runs ([collectors §6.6](collectors.md#66-keeping-daily-copies-without-publishing-collect_only)) and yesterday's was
complete. Act on the same day:

1. `lawc rates` shows whether the portal is closed. Look at its page first, then open it (§2.1).
2. `lawc-prod run <source>` goes on from today's run, and asks only for the lists, what is missing, and what came back
   unusable. It prints `why` when the copy is still not complete: a request without an answer, a document that could
   not be fetched, or a gap that the collector found, such as a list that is far too short.
3. The same document without an answer day after day keeps every copy incomplete, and the alert goes on. The other
   documents are kept all the same. Leave that one out with `[[leave_out]]` in the source's `source.toml`, when its collector
   reads that ([collectors §2.2](collectors.md#22-what-to-ask-for-and-what-to-leave-out)).

**Going on with a dead run.** The worker does this by itself on the same day, and for a first copy on any day, unless the
run stopped because the portal gave no answer. Later, what was answered before midnight is asked again. `lawc-prod run
<source> --reuse-run N` names the run to go on from: for a first copy one of any day, after that one of today.

**Reading the copies**, when the source has its reader ([collectors §6.7](collectors.md#67-reading-the-copies-later-lawc-read-copies)):

1. Ship the reader with `read_copies = true`, and leave `collect_only = true`. From that deploy on, clients see the
   source. Its daily runs still only keep copies.
2. `lawc-prod read-copies <source>` reads the oldest copy and publishes it. It prints how many are `left`. Release a held one
   (`lawc release`) before the next. After a quarantined one, mend the reader and give the command again. To leave a copy
   out, close the run that read it (`lawc runs close N --reason TEXT`): it then stands under `given_up`. Go on until none
   is left.
3. Take both lines away. **Not before:** the first daily run that publishes ends the reading of older copies.

**Room.** A row takes about 310 bytes: 1.6 million requests a year are 0.5 GB on the database's disk. The files go
to Garage, each once. Nothing deletes a file or a row of a copy.

### 2.5 The first batch of a new source

A new source may have at most 200 public documents until the owner has checked them. `first_batch` in its
`source.toml` says how many, and the code accepts no higher number. A run that would make more of them public is
held, and nothing of it is published, not its first 200 either. `lawc release` refuses it too. The sources
`nl_bwb`, `nl_op` and `eu_cellar` were public before this rule and have no such limit.

**What counts** is each document that clients could find after the run, in all runs of the source together. A document
with ten versions is one. A withdrawn one does not count, and counts again when it comes back. One document under two
ids of the same source counts as one when the reader knows that they are the same, else as two.

**Choose the batch for its hard cases:** about 50 of the 200 with several versions, and each type of document. Then
collect it with a run that finds no more than that, such as `lawc-prod backfill <source> --from D --to D`.

**A source that kept daily copies takes its batch from the oldest copy,** so that nothing of it is lost
([collectors §6.7](collectors.md#67-reading-the-copies-later-lawc-read-copies)):

1. `lawc-prod read-copies <source> --works ID ...` publishes those documents, and the copy stays to be read.
2. Check the batch and release it, as below.
3. `lawc-prod read-copies <source>` reads the same copy whole, and each time after that the next day's.

Was the whole copy read first? Then that run is held. Do step 1 all the same, and in step 3 publish the held run with
`lawc-prod release <run id>`. Do not close it, or the next command goes on to the next day's copy.

**The checklist.** The batch is right when all four hold:

1. **No difference** between a published text and its file in the second reading. Look at
   `lawc-prod check-texts <source> --open`, and settle what is there ([health §9](health.md#9-does-our-text-say-the-same-as-the-file)).
2. **No unknown mark:** `lawc-prod check-texts <source> --unknown` names none.
3. **No section matched to the wrong one** in a sample of 50 comparisons between two versions of a document.
4. **20 hard cases compared with the official page,** by a person or by a session that did not write the reader: a
   document with deletions, a large table, a formula, an annex, a file with an old and a new wording.

`lawc-prod batch show <source>` lists the documents of the batch by name, one a line, each with its link, its type and its
number of versions (`--json` for a program).

**Then release it. Only the owner gives the word for this command:**

```bash
lawc-prod batch release <source> --run N --by <who> --why '<what was checked, and how it came out>'
```

- `N` is the published run that made most of these documents public. The command names it when another is given.
- It stores who released the batch, when, why, the run and the number of documents (`first_batch_release`).
- It looks at points 1 and 2 itself, and refuses while a number is not 0, or when a run that published the batch, or that
  read one of its texts since, had no second reading. A published text that was not compared counts too (`check-texts <source> --not-checked`). So does a mark that a
  run had no room to name, as its row keeps 50: then collect the whole batch again with the better reader. It cannot see
  points 3 and 4: the reason says how those came out.
- It refuses a second release, and says who gave the first and when. No command takes one back. To stop a source after its
  release, switch it off (§6).

**After that there is no limit,** but what was held has to be published, or its documents are missing:

1. `lawc-prod release <run id>` for each run that was held, the oldest first.
2. For a source that is collected from its portal: `lawc-prod run <source> --since <the last day of the batch>`, for what
   came in between. One that reads its copies goes on with `read-copies`.

**Until then a daily run is held as well** when it finds a new document for a batch that is full. So set `enabled = true`
after the release.

### 2.6 The topics of documents

Jev, a service of TypeSafe AI, says what each document is about ([law topics](specs/270102-law-topics.md)). It is off until both
settings have a value. The worker reads them, and the one-off containers started with `run worker`.

| Setting | For |
| --- | --- |
| `LAWC_TOPICS_JEV_API_KEY` | the key. A secret: give it to the secret store, which writes `.env` (not `lawc.env`) |
| `LAWC_TOPICS_SOURCES` | the sources whose documents get topics, such as `nl_bwb,nl_op,eu_cellar`. An unknown name goes in the log as an error, and the others work |
| `LAWC_TOPICS_MONTH_CAP_DOLLARS` | what new and changed documents may cost in a month (5). At 0 nothing is asked |

**Switching it on.** The order matters: the job looks only at changes from its first pass on.

1. Put the settings in the store and recreate the worker: `docker compose -f compose.prod.yml up --detach --wait worker`.
2. Wait for the first pass, at most five minutes: `lawc_topics_last_pass_ended{reason="done"}` is 1.
3. `lawc-prod topics fill` says how many documents have no topics and what they would cost. It asks nothing.
4. With the owner's yes, ask in a container of its own, which a deploy leaves alone. It takes about two hours:

   ```bash
   docker compose -f compose.prod.yml run --detach --name lawc-topics-fill worker topics fill --max-dollars 40
   docker logs --follow lawc-topics-fill
   ```

   To leave documents out, put their publisher's ids in a file, one a line, that everybody can read. Add
   `--volume "$PWD/leave-out.txt:/tmp/leave-out.txt:ro"` before `worker` and `--without /tmp/leave-out.txt` at the end.
5. When it was cut short, remove the container (`docker rm lawc-topics-fill`) and give the command again: it goes on where it was, and
   the amount counts all fills together. A second one at the same time is refused. The job tries again what got no answer.

**Switching it off:** empty `LAWC_TOPICS_SOURCES` and recreate the worker. Topics and answers stay.

**Another source, or one that was off:** add its name, recreate the worker, **then run the fill** from step 3. What was
new while the source was off has no topics until then, and only the count in step 3 says so. The same fill is for a large
backfill of a source that is on, which can cost more than the worker may spend in a month.

**The alert "documents wait for topics":** `lawc_topics_last_pass_ended` names the reason.

| Reason | What to do |
| --- | --- |
| `cap` | the month's money is spent: raise the cap, or wait for the next month |
| `stopped` | the key is refused, the credit is gone or another model answers (the log says which): look at the account with TypeSafe AI. After the mend the job asks again within two hours |
| `made_way` | the daily runs or a publication come first: nothing, unless a publication hangs |
| `busy` | the service gives no answer: nothing, the job tries again after 10 minutes to two hours |
| `done` | a large correction is still being worked through, and `lawc_topics_waiting` falls: nothing. Or fewer than five documents got no answer, which on a quiet day can also be a wrong key: the worker's log has `some documents got no topics`, and `topic_todo.last_error` says why. When it names the key or the account, do as for `stopped` |

## 3. Migrations

`migrate` runs `alembic upgrade head` on every `up`; the API and the worker start only
after it exits 0. By hand:

```bash
docker compose -f compose.prod.yml run --rm migrate current   # the database's revision
docker compose -f compose.prod.yml run --rm migrate history   # the image's chain
docker compose -f compose.prod.yml logs migrate               # the last run's output
```

## 4. Backup and restore

**Backup.** Proxmox Backup Server backs up the VM every night, both of its disks (§10.6) at
the same moment: Garage's metadata (`_garage-meta`) on the system disk, and Postgres
(`law-collector-prod_pgdata`) on the database's disk. That disk's image is on the NAS, but
the NAS's snapshots and replica leave it out, so this backup is the database's only copy.
Enable the QEMU guest agent on the VM so the snapshot freezes the filesystems; without
it the copy is crash-consistent, which Postgres recovers from on start. Garage's blocks
(`_garage-data`) are on a NAS share (§10), outside that backup: the NAS snapshots their
dataset every hour (kept a day) and every day (kept a month), and replicates it to its
backup pool with the rest of the pool. Nothing deletes a raw snapshot, so blocks are only
ever added: a NAS snapshot taken after a VM backup holds every block that backup's
database and metadata name. That is the pairing a restore needs.

**Restore everything:** restore the VM from Proxmox Backup Server, both disks from the same
backup, and leave the dataset with Garage's blocks as it is: it is newer than the backup,
so it holds every block the backup names, and blocks the backup does not name are
harmless. If the dataset is lost too, restore it from a NAS snapshot or the backup pool,
one taken after the VM backup. Start the VM; the database's disk and the share mount, and
Postgres and Garage start (§10.2). Run `up --detach --wait api worker`. The worker retries
the jobs that were `doing` at the snapshot: at its start when the backup is more
than 300 s old (their worker's last heartbeat is the snapshot's), otherwise within 5–10
minutes (300 s with no heartbeat, then the next 5-minute tick). Each source's next run
closes a run left `running`. Then check that every block the metadata names is there:

```bash
docker compose -f compose.prod.yml exec garage /garage repair --yes blocks
docker compose -f compose.prod.yml exec garage /garage block list-errors   # once the repair is done: empty
```

A listed block is lost (a NAS copy older than the VM backup). `/garage block info <hash>`
names the objects that need it; their raw snapshots cannot be read again, and a run that
reads one (a document the source answers 304 for) fails. There is no tested repair for
that yet.

**Test a backup without touching production.** The backup holds the database's disk as an
image of its own. The home server's documentation ("Test a backup of the database") has the
Proxmox commands:

1. Restore only that image (`drive-scsi1.img`; the database is in its `pgdata` directory),
   under a new name, next to the live disk.
2. **Change the copy's file system label before attaching it.** The VM mounts the live disk
   by its label, so with two of them a reboot could mount the copy.
3. Attach the copy to the VM and mount it, here at `/mnt/dbrestore`. Start a scratch Postgres
   on it, with no network and a memory limit:

   ```bash
   docker run -d --name lawc-restore-check --network none --memory 512m \
     -v /mnt/dbrestore/pgdata:/var/lib/postgresql/data pgvector/pgvector:1.0.0-pg17
   docker exec lawc-restore-check pg_isready      # after a few seconds of crash recovery
   docker exec lawc-restore-check psql -U <POSTGRES_USER> -d <POSTGRES_DB> \
     -c "select version_num from alembic_version" -c "select count(*), max(finished_at) from run"
   docker rm -f lawc-restore-check
   ```

4. Unmount the copy, detach it and delete it. Check twice that it is the copy.

The scratch Postgres runs crash recovery and serves the copy; the latest run's time says
how old the backup is.

**How far this is tested:** on 2026-12-27 the live database's disk was restored this way, from
the first backup with both disks (18:54 CET). The scratch Postgres recovered and started
normally, `pg_amcheck` was clean, and every table had the row count from just before the
move, except three `procrastinate` tables: the app had started again 20 seconds before the
backup. Not tried: restoring the whole VM, or Garage's blocks with it.

Do not download the volume's directory from the system disk, as before the move: it is
empty there (§10.6).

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
- **Resend's key** (`LAWC_DIGEST_RESEND_API_KEY`): make a new one in Resend, put it in the secret store,
  recreate the worker, then delete the old one. Only the worker has it ([daily email §7](daily-email.md#7-set-it-up)).
- **Jev's key** (`LAWC_TOPICS_JEV_API_KEY`): make a new one, put it in the secret store, recreate the worker, then
  delete the old one. Only the worker has it (§2.6).
- **A portal's key** (`LAWC_UK_FCA_HANDBOOK_API_KEY`): §2.3. Only the worker has it.

## 6. Disabling a source

A source runs on schedule only with `enabled = true` in its `source.toml`. Once a new source
is live, count the public figures again ([landing page §7](landing-page.md#7-the-updates-page)). To stop one,
set `enabled = false` in a pull request; once that is merged and deployed (§2), the worker no longer
schedules it, and a run in progress finishes. Then count the public figures again, so the updates
page no longer calls it live. To stop all collection at once, without a
release: `docker compose -f compose.prod.yml stop worker`. That stops webhook deliveries
too; the API keeps serving. A source that blocks us is never worked around (`CLAUDE.md`).
Switching a source on: [sources §6](sources/README.md#6-launch). **First run every
planned `lawc reparse` of that source's earlier windows**: once its daily runs see a
withdrawal of a work never published, the re-parse refuses them for good (§2,
"Re-parse before a source's daily schedule is enabled").

## 7. The repair agent

It is on, on the home server, since 2026-12-30. While it is off, triage still runs and records incidents, and
their alerts fire, but no heal job is queued.

What it needs is in [`deploy/compose.agent-gate.yml`](../deploy/compose.agent-gate.yml), a second file
beside `compose.prod.yml`. It adds the **agent gate**, the only service with access to Docker, and gives
the worker the gate's socket ([the design](specs/261229-agent-gate.md)).

**Every command then names both files,** in the deploy script too:

```bash
docker compose -f compose.prod.yml -f compose.agent-gate.yml up -d --wait api worker agent-gate
```

A deploy with the first file only switches the agent off: the worker goes on without it, and the dashboard
says "switched off".

**On the home server, on and off are changes to its `law_collector_vm` role.** The role writes both env files
and the Compose files, and its deploy script runs at every deploy (§2). So a change by hand on the VM lasts
until the role or the next deploy runs.

### 7.1 Switching it on

**Once, in the role** ([what it needs](../deploy/README.md#the-home-servers-directory)): copy
`compose.agent-gate.yml` to the VM and add it to the files that the deploy script checks, use both files in every
command of that script, name `agent-gate` in its last `up`, and pull the agent's images there. Steps 1 to 3 and
5 are the role's work too. By hand, for example on a test server:

1. **The gate's folder,** `/srv/law-collector/agent-gate`: owner 10002, mode 0700. It holds the files of a
   running session and the gate's count of the money.
2. **The Anthropic key,** in a file: owner 10003, mode 0400. Only the egress proxy reads it. Its path goes in
   `LAWC_HEALER_API_KEY_FILE`. Set a monthly limit on the key in the Anthropic Console.
3. **The GitHub App's key,** in a file in `/srv/law-collector/github-app`: owner 10001, mode 0400
   ([repair agent §10.3](repair-agent.md#103-setting-up-the-github-app-the-owner-once)). In `lawc.env`:
   `LAWC_HEALER_GITHUB_APP_PRIVATE_KEY_FILE=/run/github-app/<file>` and the App's two ids.
4. **The images:** `docker compose -f compose.prod.yml --profile healer pull`. The gate never pulls one. Do
   this at every deploy, because the gate refuses a proxy that is older than itself, and keep the images when
   cleaning up (§10.8).
5. **`.env`:** `LAWC_DOCKER_GID` (`stat -c %g /var/run/docker.sock`) and `LAWC_HEALER_ENABLED=true`
   ([all variables](../deploy/README.md)). Then `up` with both files.

**To check it:** `docker compose ... ps` shows `agent-gate` healthy, and the dashboard says "ready". "no gate"
means that the worker cannot reach it: `docker compose ... logs agent-gate` has the reason. When an incident says
"pull the agent's images", the app's image arrived before theirs: run the pull of step 4 again. The incident
keeps its attempts meanwhile.

### 7.2 Switching it off

**For good:** take `LAWC_HEALER_ENABLED` out of the role's `.env` and run the role. It runs the same `up`. The
worker then asks for nothing, and the gate refuses everything.

**In a hurry,** on the VM: `docker compose -f compose.prod.yml -f compose.agent-gate.yml stop agent-gate`. It ends
a running session and removes its containers. **The next deploy starts the gate again,** so make the change
in the role as well.

### 7.3 What it did and what it cost

`docker compose -f compose.prod.yml exec worker lawc agent list`, then `... lawc agent show 13` for one
session with every step ([repair agent §7.1](repair-agent.md#71-the-record-of-a-session)). The steps, patches
and replays go after 90 days, in the hourly job that also prunes the staged items.

- **"the gate's own count says $…"** on an incident: the gate counted more than Postgres, and the higher count
  decides ([design §3](specs/261229-agent-gate.md#3-two-counts-of-the-months-money)).
- **A deploy ends a running session.** Its containers are removed, and its incident goes to `unhealed` once the
  session counts as lost (twice the session timeout). So deploy while no session runs.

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
- **Several public names.** `LAWC_PUBLIC_HOSTNAME` is the main address. List every other
  name that reaches this deployment in `LAWC_EXTRA_REFUSED_HOSTS`, such as an old address
  that still serves or a domain that only redirects. A zone apex covers `www.` and the
  other names under it. After a move, keep the old address in the list.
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
- **Cloudflare Access.** `constanto.eu` needs no step: no Access application covers it,
  so requests reach the API without a login (seen from outside on 2026-12-31). The old address is under an Access
  application and keeps its **Bypass** policy for everyone, set by hand in Cloudflare
  Zero Trust, for as long as it serves the API: API clients send a key, not a browser login.
- **Secrets as files.** The secret store writes `.env` and `lawc.env` (mode 0600) and the
  agent's key files. Generate them once: `openssl rand -hex 32` for each Garage secret
  and token, `openssl rand -hex 24` for `POSTGRES_PASSWORD`, `GK` plus
  `openssl rand -hex 12` and `openssl rand -hex 32` for the S3 key, and
  `docker run --rm --entrypoint python ghcr.io/johnmathews/law-collector:latest -m lawc.webhooks keygen`
  for the signing key.
- **The firewall.** The VM may reach the internet and its gateway's DNS, not the home
  network; Traefik may reach port 8000 and Prometheus the two metrics ports
  ([webhooks §6](webhooks.md#6-requests-only-to-the-public-internet)). There is one exception, for the daily
  email: the VM may reach Grafana's address and port, and nothing else there
  ([daily email §3](daily-email.md#3-the-alerts-from-grafana)). Without it the email says that alerts are missing.
- **Prometheus** scrapes two targets: `<VM LAN address>:9102/metrics` (the API) and
  `<VM LAN address>:9100/metrics` (the worker). Port 8000 answers 404 there.
- **Grafana.** Load `deploy/grafana/dashboards/` and `deploy/grafana/alerts/` through
  file provisioning, and check that Prometheus's uid is `cethp6u3gnwg0b`
  ([health §8](health.md#8-grafana-dashboard-and-alert-rules)). To see the stale alert
  fire without waiting 36 hours, test it on a temporary copy of the rule, as health §8
  describes; never ship a shorter threshold.
- **The daily email.** The Resend domain and key, four variables in `.env` (the role writes it), and the alert
  rule after the first email ([daily email §7](daily-email.md#7-set-it-up)).
- **Garage's blocks on the NAS.** The dataset and its share, the home server's mount and
  alert, and the one-time move (§10.4); the staging retention's `lawc.env` line, which
  now repeats the default (§10.5); growing either of the VM's disks when it runs short (§10.6).
- **Branch protection on `main`.** One approving review, with a bypass for repository
  admins, and `ci-ok` required for everyone. GitHub applies a ruleset's bypass to all
  its rules, so use two rulesets: `ci-ok` with no bypass, and the review with the admin
  bypass. The healer's GitHub App bypasses neither. **Automatically delete head
  branches** is on (since 2026-12-21), so a merged pull request's branch goes with it; a
  later fix for the same incident makes its `heal/` branch again.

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
capacity 10 GiB, see below) and applies it, waits until Garage reports healthy, imports the app's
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

**The layout capacity is a weight, not a limit.** The 10 GiB (`GARAGE_CAPACITY_BYTES`,
set only while the layout is at version 0) tells Garage how to spread partitions across
nodes. A test node stored 10 MiB under a 1 MiB capacity with every PUT answered 200, and
applying a new capacity moved no data. The real cap is the NAS dataset's `refquota`
(§10.7). After the move to `swift` the owner sets the layout to match, so `layout show`
reads 100G: `garage layout assign -c 100G <node>`, then `garage layout apply --version 2`.
A higher `refquota` needs no new layout.

**One node, one copy.** `replication_factor = 1`: Garage keeps a single copy of each
snapshot, so the backups (§4) are the only other copies
([ADR-0004 §3](adr/0004-garage-raw-snapshots.md#3-consequences)): the NAS's snapshots and
replica for the blocks, the VM's backup for the metadata. Lose `garage-data` without
them and the evidence the API cites (each document's SHA-256) is gone, while Postgres
still names it.

## 10. Garage's blocks on the NAS, and the VM's disk

Garage's blocks (its `data_dir`, the `garage-data` volume) live on the home server's NAS:
the dataset `swift/law-collector` on the `swift` pool, exported over NFS to the VM alone
and mounted over the volume's directory on the VM, `/var/lib/docker/volumes/law-collector-prod_garage-data/_data`.
The `swift` pool is one SSD and unencrypted. The owner chose it on 2026-12-20 ("encryption
of public documents is not important"); the blocks were first on an encrypted, mirrored
HDD pool (`tank`). The owner accepts the single SSD: the dataset has the NAS's daily
snapshot (09:30, kept two weeks) and a replica on its backup pool, so a failed SSD loses
at worst about a day of blocks, which re-running those sources' fetches recovers.
Garage's metadata (`garage-meta`, a SQLite database it writes on every request) stays on
the VM's system disk. Postgres has a disk of its own (§10.6). The blocks grow with every
backfill and the system disk is small; the NAS has room and snapshots and replicates the
dataset. The Compose file is
the same: the containers mount the same volume, and Docker hands them the host's mount.
The home server's `law_collector_vm` role owns the mount, the check that watches it and
the alert (the home server's documentation, "Garage's blocks on the NAS"). The move is
owner-run, once (§10.4).

### 10.1 What keeps Garage safe

- **`data_fsync = true`** ([`garage.toml`](../deploy/garage/garage.toml)). A PUT succeeds
  only once each block file and its directory are synced to the NAS. Over NFS a write the
  server refuses, such as one to a full dataset, shows only at that sync: without it, a
  PUT was acknowledged and left a truncated block, and `put` never writes an existing key
  again. The W30 test used a 3 MB PUT to a share with 1.5 MB free. It shows that a
  refused write now fails the PUT. It does not show what a full disk does to Garage
  itself, which depends on the size of the PUT (§10.7), and a 3 MB PUT refused by a bucket
  quota proves only the clean 403 path.
- **A hard mount.** A share that stops answering stalls Garage's reads and writes until
  it answers again. Nothing returns an I/O error halfway through a block.
- **The marker check.** Garage keeps a `garage-marker` file in `data_dir` and refuses to
  start without it: "Could not find expected marker file `garage-marker` in data
  directory ..., make sure this data directory is mounted correctly." A Garage started
  without the share exits 1, and Docker starts it again (`restart: unless-stopped`, at
  most a minute apart) until the share is there.
- **The guard.** The VM's own directory under the mount stays empty and immutable
  (`chattr +i`). Were Garage's metadata ever lost too, Garage would write a new marker into
  an empty directory and start; the guard makes that, and any block written there, fail
  with "Operation not permitted".

### 10.2 Boot

**The VM needs the NAS to start**, because the image of the database's disk is there (§10.6).
Both run on the same host. If the VM cannot start because the NAS does not serve yet, the
home server tries again every 30 seconds for up to 2 hours. After that, start the VM by
hand. Inside the VM, Docker waits up to 30 seconds for the database's disk. Without the disk,
Postgres cannot write to the empty directory under the mount and stops, so it never starts
a new, empty database; Docker starts it again until the disk is there.

**Garage's blocks may come later.** Garage waits at its marker check. The role's timer tries
the mount every minute, so the share is mounted within a minute of the NAS serving it, and
Garage starts within another minute. The worker's runs fail meanwhile and the next
scheduled run collects again. The API does not read Garage and serves throughout.

### 10.3 When the share is gone

This is about Garage's share alone. When the whole NAS is away, the database waits too
(§10.6).

What the app sees, measured on the development machine (§11):

| | The NAS stops answering (down, unreachable) | The dataset is locked or not exported |
| --- | --- | --- |
| HEAD | 200, from the metadata | 200, from the metadata |
| GET of 3 KiB or more | 200 and the headers, then the body stalls until the client's 60 s read timeout | 200 and the headers, then the body ends at 0 bytes |
| GET under 3 KiB | served: Garage keeps it in the metadata | served |
| PUT | stalls until the client times out; nothing stored | 503; nothing stored |
| `garage status` (the healthcheck) | times out: unhealthy | answers: healthy |

`S3BlobStore` turns each failure into `BlobStoreError` (a short body fails its SHA-256
check as `BlobIntegrityError`), so fetches fail and the run ends failed; nothing
half-written is acknowledged. Once the share is back, Garage serves again on its own,
with no restart. The healthcheck misses a locked dataset, so the home server watches the
mount itself, every minute, and alerts ("Garage blocks unreachable").

While the share hangs, anything that reads the mount hangs with it: use `df -x nfs4`,
not `df`, and not `docker system df -v`, which walks every volume.

**Never `docker volume rm` the `garage-data` volume, and never `docker volume prune
--all`, `docker compose down -v` or `docker system prune --volumes`, while the share is
mounted.** Docker deletes a volume's directory recursively, through the mount: the
blocks on the NAS go with it. Only the NAS's snapshots bring them back. The same commands
delete the database in `pgdata`, and only last night's VM backup brings that back.

### 10.4 Moving the blocks to the NAS, once

Between backfills, with no run going. The NAS share and the role's part come from the
home server's documentation, which this follows; these are the app's side and the proof.
As root, in the app directory, holding the deploy lock for the whole move so no deploy
recreates Garage halfway (`flock --wait 600 . bash`):

1. Nothing is running: no `lawc-hand-*` or `lawc-backfill-*` container
   (`docker ps -a --filter name=lawc-`), and no run in progress (`select id from run where
   status = 'running'` returns nothing). Note what Garage holds:
   `docker compose -f compose.prod.yml exec garage /garage bucket info lawc-raw`.
2. Write down the SHA-256 of every raw snapshot, for the read-back in step 6:

   ```bash
   docker compose -f compose.prod.yml exec -T postgres sh -c \
     'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Atc "select sha256 from raw_snapshot order by sha256"' \
     > /root/raw-snapshots.txt
   ```

3. Stop the worker, then Garage: `docker compose -f compose.prod.yml stop worker garage`.
   The API keeps serving.
4. Copy the blocks to the share, mounted at a temporary path, and compare. With the NAS
   mapping every user to one, keep modes and times but not owners
   (`--no-owner --no-group`):

   ```bash
   DATA=/var/lib/docker/volumes/law-collector-prod_garage-data/_data
   rsync -a --no-owner --no-group "$DATA/" /mnt/garage-new/
   rsync -a --no-owner --no-group --checksum --dry-run --itemize-changes "$DATA/" /mnt/garage-new/   # prints nothing
   chmod 0750 /mnt/garage-new        # rsync -a copied $DATA's 0755 onto the share's top directory
   stat -c '%u:%g %a' /mnt/garage-new                                                                # 1001:3003 750
   find "$DATA" -type f | wc -l; find /mnt/garage-new -type f | wc -l                                # equal
   ```

   The `chmod` comes after the dry-run, which would otherwise report the mode. Once the
   share is mounted over the volume's directory, `stat -c '%u:%g %a' "$DATA"` reads the
   same.

5. Keep the old copy and swap: unmount the temporary path,
   `mv "$DATA" /srv/law-collector-garage-data.pre-nas` (the same disk, instant), then
   `mkdir -m 0755 "$DATA"`. The home server's role guards the empty directory and mounts
   the share over it.
6. Start Garage, check, then read every snapshot back through the app, each checked
   against its SHA-256:

   ```bash
   docker compose -f compose.prod.yml up --detach --wait --no-deps --pull never garage
   docker compose -f compose.prod.yml exec garage /garage bucket info lawc-raw   # as in step 1
   docker compose -f compose.prod.yml up --detach --wait --no-deps --pull never worker
   docker compose -f compose.prod.yml exec -T worker python -c '
   import asyncio, sys
   from lawc.blobstore.s3 import S3BlobStore
   from lawc.config import Settings
   store = S3BlobStore.from_settings(Settings())
   shas = sys.stdin.read().split()
   async def main() -> int:
       bad = 0
       for sha in shas:
           try:
               await store.get(sha)
           except Exception as error:
               bad += 1
               print("FAILED", sha, type(error).__name__, error)
       print(f"read back {len(shas) - bad} of {len(shas)} snapshots, each checked against its sha256")
       return 1 if bad or not shas else 0
   sys.exit(asyncio.run(main()))
   ' < /root/raw-snapshots.txt
   ```

   It prints `read back N of N` and exits 0; any `FAILED` line, or an empty list, exits 1.
7. Release the lock (`exit`). Delete `/srv/law-collector-garage-data.pre-nas` only after
   the first backfill on the share has read back too, and a VM backup and a NAS snapshot
   have run since.

**Back to the VM's disk:** stop the worker and Garage under the lock, copy the share's
blocks over the old copy (they are only ever added, so `rsync -a` from the share adds the
new ones), take the share off (the home server's documentation), clear the guard
(`chattr -i`), put the old copy back in place of the empty directory, start Garage and
read back as in step 6.

### 10.5 Staging retention

A finished run's staged documents stay in Postgres (`staged_item`) for
`LAWC_WORKER_STAGED_ITEM_RETENTION_DAYS`, **3** by default; the hourly housekeeping then
deletes them, 20,000 rows a job (§1). Each source's latest published run keeps its
items whatever the value, and so do held, quarantined and running runs. A run that stopped at a
closed portal keeps its items while the portal is closed, and for this period after it opened (§2.1).
A backfill run in windows leaves every earlier window's documents for the whole period.

Three days is the owner's choice of 2026-12-21. The default was 14; the home server ran 3
in `lawc.env` through the first backfills, and the value stays. W26's recovery needs
minutes: the five-minute sweep publishes a dead publish again, and quarantines the run
after its third attempt, within about half an hour. Three days also covers a weekend with
the worker down. A run that finished more than 3 days ago and never published is past
saving (`republish_run` skips it); run the source again. A longer value keeps more of the
disk in staged documents nothing reads (§10.8).

**Before lowering it**, two read-only queries
(`docker compose -f compose.prod.yml exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'`),
with the new value in place of `3 days`. Runs whose publish died that the new value
would put past saving: publish each first, under the old value, or collect its window
again later.

```sql
select r.id, s.key, r.kind, r.finished_at
from run r join source s on s.id = r.source_id
where r.status = 'succeeded' and r.verdict is null
  and r.finished_at < now() - interval '3 days'
  and exists (select 1 from staged_item i where i.run_id = r.id)
order by r.id;
```

Backfill windows that were blocked or held. A held run keeps its staged documents whatever
the value. A blocked one loses them some time after its portal was opened again: continue it
before that with `--reuse-run`, or collect its window again (§2.1).

```sql
select r.id, s.key, r.verdict, r.verdict_reason, r.started_at, r.finished_at,
       (select count(*) from staged_item i where i.run_id = r.id) as staged
from run r join source s on s.id = r.source_id
where r.kind = 'backfill' and r.verdict in ('blocked', 'held')
order by r.id;
```

**`lawc publish` reads the value too**: run it as
`docker compose -f compose.prod.yml run --rm worker publish <run_id>`, which reads
`lawc.env`. Started any other way, it uses the default (3 days), so a `lawc.env` that sets
another value would give it a cutoff the housekeeping does not use. Postgres keeps
the space of deleted rows for its next writes rather than giving it back to the disk, so
the disk stops growing rather than shrinking.

The home server's `lawc.env` line for it (3) now repeats the default. It can stay, or go
between runs; taking it out needs the API and the worker recreated
(`up --detach --wait api worker`), and only once an image with the 3-day default is live,
or retention would go back to 14 days.

### 10.6 The VM's two disks

Since 2026-12-27 Postgres's data is on a second virtual disk (ext4), whose image is on the
NAS's SSD pool. The home server's `law_collector_vm` role mounts it over the `pgdata`
volume's directory, so the Compose file and the paths in the containers are the same.

| | System disk (`/`) | Database's disk |
| --- | --- | --- |
| Holds | the system, Docker's images, containers and logs, Garage's metadata | `pgdata`: everything Postgres stores |
| Size, free on 2026-12-27 | 63 GB, 29 GB free | 118 GB, 90 GB free |
| What grows it | deploys, logs, one-off containers | every published version; staged documents during a backfill |
| Keep free | 15 GB | 15 GB |

**Check both before each backfill:**

```bash
df -h / /var/lib/docker/volumes/law-collector-prod_pgdata/_data
```

Two different file systems must show. If both lines say `/`, the database's disk is not
mounted and the second line says nothing about the database. Two alerts of the home server
fire under 20 GiB free for 15 minutes: "law-collector: VM disk low" for `/`, and
"law-collector: database disk low" for the database's disk (since 2026-12-27).

Growing a disk is the owner's decision (the home server's documentation). Do it before a
backfill would bring free space under 15 GB, not during one.

**The old copy** of the database, 23 GB, is still on the system disk beside the volume's
directory (`_data.before-swift`). It misses everything written since the move. Only the
owner decides when it goes.

**When the NAS is away while the VM runs**, Postgres's reads and writes wait, and go on when
it is back:

- **Requests that need the database hang**, and `/readyz` answers 503 within about 5 seconds
  ([API §2](api.md#2-endpoints)). Point the alert at it, with a delay of 5 minutes: it is
  also 503 while the worker is down, as during a deploy. `/healthz` does not read the
  database, so it still answers 200 and the API's container stays healthy.
- **Why the API says it is not ready** is in its log, as `not ready: ...`:

  ```bash
  docker compose -f compose.prod.yml logs api | grep '"msg": "not ready' | tail -3
  ```

- **If `/readyz` stays 503 while other requests work**, the server process of its own
  connection is stuck. Restarting the API clears it.
- **A run waits with it.** Free space may still read as normal; what shows the outage is a
  staged count that stops growing or a query that gets no answer.
- **What was tested** on 2026-12-27: with the storage traffic cut for 150 seconds, a write on
  a test disk waited 149 seconds and finished, with no row lost and no disk error. The live
  database was not on that disk. A real restart of the NAS has not been tried. How requests
  and runs behave follows from the code and this test.

### 10.7 The cap

The dataset has `refquota=250G`: 250 GiB of disk, set on the NAS, not a Garage bucket
quota. It was 100G until 2026-12-27, when the owner raised it for the consolidated EU texts.
Two sizes describe one store:

- **Disk use** is what the quota counts. Garage compresses blocks (zstd). On 2026-12-27
  the dataset's `refer` was 23.3 GB.
- **Garage's count** is the objects as uploaded. On the same day it was 99.7 GB, about four
  times the disk use. On 2026-12-20 it was six times (65.0 GB for 10.8 GB).

The ratio keeps falling: new EU files are ZIPs, which Garage cannot compress further. So
don't work out the space left from Garage's count. For a large EU backfill, take the size of
its files as disk use, and read the dataset's free space on the NAS, not `bucket info`.

**A full dataset** does not refuse cleanly. Tested on tmpfs with a throwaway
`dxflrs/garage:v2.6.0`, PUTs of 1 MiB and 2 MiB got 503 ServiceUnavailable ("Could not
reach quorum of 1 ... IO error: No space left on device"), while PUTs of 3 MiB or more got
no answer at all. The same test over NFS, against the real dataset with a 64 MiB
`refquota` and the production `garage.toml`, split the same way with the cutoff a little
higher (2026-12-20): PUTs of 1 to 3 MiB got 503 in about 0.1 s ("IO error: Quota exceeded
(os error 122)"), and PUTs of 5 MiB and 20 MiB got no response within 90 s. GETs still
worked. A large PUT's client then waits for its timeout: `src/lawc/blobstore/s3.py` uses a 60 s read
timeout and 3 attempts, about three minutes for each such document. A bucket quota would
refuse with 403 AccessDenied instead, but it counts Garage's inflated size.

**The alert** that warns first is the home server's Grafana rule "law-collector: Garage
store nearly full" (free space under 20% of the dataset, now 50 GiB, for 30 minutes). Act on it by
raising the `refquota` or pausing backfills. The runbook for the share is the home
server's `documentation/law-collector.md` §11.

### 10.8 Housekeeping: reclaiming disk

Two disks fill up (§10.6). On the system disk: an image left behind by every deploy, one-off
containers that have exited, and the package and journal caches (step 2). On the database's
disk: staged documents that Postgres keeps (steps 3 and 4). Do this check **weekly**, **after
each backfill** and **before starting one**, and whenever either disk has less than 25 GB
free. Note free space before and after in the hand-over or journal. The home server runs
step 2 every day on a timer, with a 500 MB journal cap, and alerts below 20 GiB free on
either disk (§10.6).

**1. Take stock (read-only).**

```sh
df -h / /var/lib/docker/volumes/law-collector-prod_pgdata/_data
docker system df
journalctl --disk-usage
du -sh /var/cache/apt
```

In Postgres (`docker compose -f compose.prod.yml exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'`):

```sql
-- the largest tables, and whether they hold dead rows
select c.relname, pg_size_pretty(pg_total_relation_size(c.oid)) as total,
       s.n_live_tup, s.n_dead_tup
from pg_class c join pg_stat_user_tables s on s.relid = c.oid
order by pg_total_relation_size(c.oid) desc limit 8;

-- staged documents per run, and why each run still has them
select r.id, src.key, r.kind, r.status, r.verdict, r.finished_at, count(i.id) as staged
from run r join source src on src.id = r.source_id
join staged_item i on i.run_id = r.id
group by r.id, src.key order by r.id;
```

`staged_item` is usually the only large table with space to win: its documents sit in
its TOAST table. The published tables only grow with the collection.

**2. Remove what nothing needs (no approval needed).** This frees the system disk and touches
no data:

```sh
# exited one-offs (hand runs, backfill windows); one at a time, never a running one
docker ps -a --filter status=exited --filter name=^lawc- --format '{{.Names}}' | xargs -r -n1 docker rm
# images no container uses and no tag names: one is left by every deploy
docker image prune -f
docker builder prune -f
apt-get clean
journalctl --vacuum-size=100M
```

- Never `docker image prune -a`, `docker volume prune`, `docker system prune --volumes`
  or `docker compose down -v`. The volumes hold Postgres and Garage.
- A running one-off keeps the image it started from, even after later deploys. Prune
  leaves an image in use alone.
- Each deploy leaves one dangling image of about 380 MB. Their layers overlap, so a
  week of merges is about 1 to 2 GB.

**3. Staged documents nothing will use (the owner's yes).** The hourly retention (§10.5)
deletes the staged documents of published, blocked and never-judged runs (a blocked run's
only after its portal was opened again). It keeps two
kinds **for ever**:

- `held` and `quarantined` runs' documents, because they may yet be released or
  reprocessed;
- each source's latest published run's documents. They are the repair agent's last-good
  evidence (`lawc.healer.bundle.find_evidence`), so they are never candidates, and a run
  keeping rows for this reason is not stuck.

It also skips a source whose run lock is held, so a long backfill delays its source's
pruning. Ask the owner before deleting a held or quarantined run's staged documents. A
good case is a run superseded by a later published run of the same window, and named
by no planned `lawc reparse` (a re-parse reads its run's staged rows; `--all` needs
every one), or a quarantined run whose `lawc reparse --all` has since published. Delete only
while that source's run lock is free (no run of the source is `running`), and in
batches, so that no transaction holds a run's staging for long:

```sql
-- repeat until it reports DELETE 0
delete from staged_item
where id in (select id from staged_item where run_id = <run id> limit 20000);
vacuum (verbose) staged_item;
```

The run row stays. Postgres keeps the space of deleted rows for its next writes rather
than giving it back to the disk (§10.5), so the next backfill's staging fills it first.

**4. Give Postgres's space back to its disk (only between runs).** `vacuum full
staged_item` rewrites the table to its live size. It takes an exclusive lock, so every
run's staging waits until it ends, and it needs free space on the database's disk about the
size of the live rows. Run it only when no run is `running`
(`select id from run where status = 'running'`), away from the daily schedules (06:30,
06:45 and 07:15 Amsterdam time), and only when the space is needed, not routinely.

**Not part of housekeeping:** Garage's blocks. Raw snapshots are the evidence behind
every published version, and `lawc reparse` reads them. The NAS quota and its alert
watch their size (§10.7).

**Measured on 2026-12-21**, after the nl_bwb backfill, when Postgres was still on `/`: step 2 freed about 5 GB (28 GB free
before, 33 GB after). 15 exited one-offs went, then their 15 dangling images (2.9 GB),
an unused older WUD image (0.66 GB), the build cache, the apt cache (0.57 GB) and the
journal (from 385 MB to 72 MB). In Postgres, `staged_item` held 11 GB, all live rows
(no dead rows). Most belonged to published windows waiting for the retention, or to
eu_cellar runs held back by run 16's lock. Each source's latest published run kept its
rows as evidence. With the owner's yes, step 3 deleted the 96,583 staged rows of four
quarantined runs that later runs had superseded. The vacuum freed about a third of the
TOAST table for reuse, and the table stayed 11 GB on disk.

## 11. Verification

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

§10 (W30, 2026-12-17): `tests/deploy/test_garage_config.py` pins `data_fsync` and the
volume names the home server's mount follows. On the development machine, Garage v2.6.0
ran as root on a kernel NFSv4.2 share that maps every user to one (as the NAS does),
hard-mounted over an immutable ext4 directory with the home server's mount options: a
PUT and GET matched their SHA-256; with the share unmounted Garage stopped at its marker
check and wrote nothing; the failures in §10.3's table were measured there, and each
recovered without a restart once the share was back; a full share showed the truncated
block without `data_fsync` and a refused PUT with it; `docker volume rm` deleted the
contents of a mounted volume and stopped at the immutable directory beneath. §10.4's
read-back ran against the local stack (two blobs read back, a missing one and an empty
list refused). The move, the NAS share and the drills on the VM are the owner's and have
not run yet.

§4, §10.2, §10.6 and §10.8 for the database's own disk (W52, 2026-12-27): `df` on both paths,
the mounts, the sizes and §10.8's step 1 were read on the deployed VM, read-only. The move,
the restore and the 150-second test were done from the home server's repository and are
taken from its notes. What `/healthz` reads comes from `src/lawc/api/app.py`. Not run for this
change: every command that changes something (§4's restores and Garage repair, §10.8's
steps 2 to 4).

`/readyz` in §10.6 (W53, 2026-12-27): `tests/api/test_api_readyz.py`, and a throwaway Postgres
frozen for 40 seconds, against which every answer was 503 within 4.01 seconds. A disk that
really hangs under Postgres was not tried.

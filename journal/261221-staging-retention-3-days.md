# Staging retention: 3 days by default

The owner chose on 2026-12-21 to keep the staging retention at 3 days for good, rather than
restoring 14 after the first backfills, as `docs/operations.md` §10.5 had said. The
default of `LAWC_WORKER_STAGED_ITEM_RETENTION_DAYS` is now 3 (`src/lawc/config.py`,
`.env.example`), and the docs that quoted 14 say 3.

## Why

- Recovery needs minutes, not days. The five-minute sweep publishes a dead publish again
  and quarantines the run after its third attempt, within about half an hour. Three days
  still covers a weekend with the worker down.
- What the retention keeps for good is unchanged: held, quarantined and running runs, and
  each source's latest published run (the repair agent's evidence).
- At 14 days every published backfill window's staged documents sat in Postgres for two
  weeks. On 2026-12-21 `staged_item` held 11 GB of a 19 GB database
  (`docs/operations.md` §10.8).

## Order of the two changes

The home server's `lawc.env` already sets 3. That line must stay until an image with
the new default is live; taking it out earlier would put retention back to 14 days. After
that it only repeats the default.

## Same day

The owner also approved a daily timer for the safe clean-up (step 2 of §10.8), a 500 MB
cap on the VM's system journal and an alert below 20 GiB free on the VM's disk. Those are
home-server configuration: the drafts went to the owner for the home-server repository.

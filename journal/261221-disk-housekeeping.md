# Disk housekeeping on the home server

> Purpose: record why a housekeeping procedure exists (docs/operations.md §10.8), what the first pass freed, and what it leaves to the owner.

## 1. Why

The owner asked on 2026-12-21 to stop wasting disk, in Postgres or anywhere else, and wanted a procedure because the task will recur. After the nl_bwb backfill the VM had 28 GB free. The stop line for a backfill is 15 GB, and the nl_op backfill and the EU in-force runs were still to come.

## 2. Where the space went

- **Deploys.** What's Up Docker pulls each new `latest` and leaves the previous image dangling: about 380 MB per merge, 15 of them in five days.
- **One-off containers.** Hand runs and backfill windows are started with `docker compose run --detach --name ...` and never removed. Each pins the image it ran, so their images could not be pruned either.
- **Caches.** The apt cache held 565 MB and the systemd journal 385 MB.
- **Staged documents.** `staged_item` held 11 GB in its TOAST table, all live rows. The 3-day retention deletes a published run's rows, but it skips a source while its run lock is held, and it keeps `held` and `quarantined` runs for ever. Four quarantined runs, superseded by later published runs, held 3.6 GB.

## 3. Decisions

- **Routine steps need no approval.** Removing exited one-offs, dangling images, the build cache, the apt cache and old journal files touches no data. Prune never uses `-a` and never touches volumes.
- **Staged rows of held or quarantined runs need the owner's yes.** They are kept by design (release or reprocessing). A run superseded by a later published run, and not named by a planned `lawc reparse`, is the case to propose.
- **`vacuum full` only when the space is needed.** It locks `staged_item`, which stalls any run's staging, so it waits for a gap between runs. Deleted rows are otherwise reused by the next staging, so the disk stops growing even without it.
- **Garage's blocks stay out of housekeeping.** They are the evidence for published versions and the input of `lawc reparse`. The NAS quota and alert watch them.

## 4. The first pass

Step 2 on 2026-12-21 freed about 5 GB: 28 GB free before, 33 GB after.

## 5. Left open

- **Automation.** A weekly timer for step 2 and a journald size cap would belong to the home server's `law_collector_vm` role. That is the owner's to decide and change.
- **Recurring growth.** Removing one-offs as each window ends (`docker rm` after the run's report) would stop them pinning images in the first place.

# W30: Garage's blocks on the NAS

> Purpose: record why Garage's block store moves from the VM's disk to an NFS share on the
> home server's NAS, what keeps that safe, what was tested and how, and what is left for
> the owner. The runbook is [operations §10](../docs/operations.md#10-garages-blocks-on-the-nas-and-the-vms-disk);
> the home server's side is its `law_collector_vm` role and documentation.

## 1. Why

The VM's disk is 64 GB, 52 GB free on 2026-12-17, and the backfills ahead grow two things
on it: Garage's blocks (every raw snapshot, kept for good) and Postgres (staged documents
while a run publishes, then the published tables). The NAS has terabytes on a mirrored
pool with snapshots and replication. Only the blocks move. Garage's metadata is a SQLite
database written on every request, and Postgres is a database: both stay on the local
disk, where the VM's backup copies them together.

## 2. Decisions

- **Mount over the volume's directory; no Compose change.** The share is mounted on the
  host at `/var/lib/docker/volumes/law-collector-prod_garage-data/_data`. Docker 29 gives
  the containers' volume mounts slave propagation from the host, so Garage sees the share
  whether it was mounted before or after the container started (checked on Docker 29 with
  a tmpfs). `deploy/compose.prod.yml` is untouched, so the home server's deploy check and
  What's Up Docker carry on as they are. A Compose `nfs` volume was the alternative: it
  changes the Compose file and the volume, and Docker mounts it only at container start,
  with no retry.
- **A pool with two disks, not one.** The raw snapshots are the evidence the API cites and
  the source for any rebuild, so the dataset is on the NAS's mirrored pool, not its
  single-disk SSD pool. The write rate is small (daily runs, and backfills spread over
  days), so the SSD pool's speed buys nothing here.
- **`data_fsync = true` in `garage.toml`.** On NFS a write the server refuses (a full
  dataset) shows only when the file is synced or closed, and Garage ignores the error
  from close. Without the setting, a 3 MB PUT to a share with 1.5 MB free was
  acknowledged, leaving a zero-length block and a truncated one. With it, the PUT got a
  503, nothing was stored, and the same PUT worked once there was room.
  `S3BlobStore.put` never writes an existing key again, so a block lost that way would
  stay lost. It costs one sync per block (at most 1 MiB), which the NAS's log devices
  absorb at this write rate. It also applies to the local stack, harmlessly.
- **A hard mount.** A soft mount returns an I/O error after its retries, which can land
  in the middle of a block. Hard stalls instead, and SIGKILL still ends a stalled reader.
- **Guarding the directory under the mount.** Garage refuses to start without its marker
  file, which protects against a missing share as long as the metadata survives. The
  directory under the mount is also made immutable. With fresh metadata and no share,
  Garage then failed with "Operation not permitted" and wrote nothing; without the guard,
  it wrote a new marker on the VM's disk and would have started there.
- **Not waiting for the NAS at boot.** The NAS runs on the same host as the VM, so after
  a reboot of that host it may still be booting when the VM is, and it can reboot or hang
  at any time. Making Docker wait for the mount would hold the API and Postgres with it,
  so Garage stops at its marker check, Docker starts it again at most a minute apart, and a
  timer mounts the share once it is served.
- **The dataset is the owner's call.** A dataset of its own, encrypted, that unlocks at
  boot the way the NAS's other encrypted datasets do; the home server's documentation has
  the details. Nothing in the app depends on which.
- **A deploy checks Garage first.** With the blocks on the NAS, Garage is down whenever
  the NAS is. A deploy then would recreate the API and the worker, and `up` would fail
  waiting for `garage-init`, leaving both created and never started. The home server's
  deploy script stops before anything changes unless Garage is running and healthy.
- **A signal of its own.** Garage's healthcheck (`garage status`) times out while the NAS
  hangs, but stays healthy while the dataset is locked, though every GET then fails. The
  home server writes per-minute node-exporter metrics for the mount and alerts on them.
- **Staging retention of 3 days during the backfills.** W26's recovery needs minutes. The
  default 14 days keeps every earlier backfill window's staged documents in Postgres for
  two weeks. The latest published, held and quarantined runs keep theirs regardless.
  Restore the default when the backfills are done (operations §10.5).

## 3. Tested

On the development machine (Docker Desktop, kernel 6.12): a kernel NFSv4.2 server
exporting a separate file system with every user mapped to one uid and gid, as the NAS's
share does. A client hard-mounted it over an immutable ext4 directory with the home
server's options, and Garage v2.6.0 ran as root on it, as on the VM:

- PUT and GET matched their SHA-256; files on the share belonged to the mapped user;
  objects under 3 KiB stay in the metadata.
- Share unmounted: Garage exits 1 at its marker check and the directory stays empty;
  mounted again, it starts and serves.
- NAS unreachable (packets to 2049 dropped): HEAD 200, GET stalled until the client's
  timeout, PUT never stored, `garage status` timed out; back after the rule went, no
  restart.
- Export withdrawn (as a locked dataset): GET ended at 0 bytes, PUT 503, `garage status`
  still healthy; back on its own after re-export.
- `docker volume rm` with the share mounted deleted the share's contents, then stopped
  at the immutable directory beneath. Unmounted, it deleted nothing. Docker copies image
  content into a volume only when the image has some at the mount path, and the Garage
  image has none, so no `up` or recreate copies or chowns into the volume.
- The read-back in operations §10.4 ran against the local stack: two blobs read back,
  while a missing one and an empty list exit 1.

Not tested here: the NAS itself (its share, snapshots and a real lock or reboot), the
VM's own kernel and systemd at boot, and the move. Those are the owner's steps, with the
drills in the home server's documentation.

## 4. Deploy sequence for `data_fsync`

`garage.toml` is one of the three files the home server's deploy compares with its
vendored copy. After this merges, the next image's deploy stops with "deploy files
changed upstream" (nothing changes; the old image keeps serving). Sync the role's copy
and its revision to the merge commit, then run the role: it copies `garage.toml`,
recreates Garage under the deploy lock, and deploys the image. `compose.prod.yml` does
not change.

Merging therefore stops the home server's automatic deploys until that sync, and the sync
recreates Garage, which needs a gap between backfill windows. Merge this when such a gap
is near.

## 5. Left open

- Growing the VM's disk is the owner's call. With the blocks off it, Postgres alone may
  still approach the run's 15 GB floor during the largest backfills (operations §10.6).
- A block lost for good (a NAS copy older than the VM backup) has no tested repair. Its
  objects stay in the metadata, and a 304 that reads one fails the run.
- Garage's monthly scrub reads every block over NFS and keeps the NAS's disks spinning
  while it runs. It is left on: it is the only check that every block is there and whole.

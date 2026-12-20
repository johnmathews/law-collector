# Garage's blocks move to swift, capped at 100 GiB

> Purpose: record the owner's decision of 2026-12-20 to put Garage's blocks on the `swift` pool, the cap, and what a full store does.

## 1. Decision

Garage's blocks (`data_dir`) were to live on `tank/collections/law-collector`, an encrypted dataset on a mirrored HDD pool. The owner decided on 2026-12-20: "lets put it on swift for now - encryption of public documents is not important" and "lets give garage a max capacity of 100gb".

- New dataset `swift/law-collector`: `swift` is one SSD (888 GB) and unencrypted.
- The cap is ZFS `refquota=100G` on the dataset: 100 GiB of disk, not a Garage bucket quota.
- Backups: the NAS's daily snapshot (09:30, kept two weeks), replicated to its backup pool. Accepted risk of the single SSD: at worst about a day of blocks lost, recovered by re-running those sources' fetches.
- Home server tracking issue: [johnmathews/home-server#643](https://github.com/johnmathews/home-server/issues/643).

## 2. Two sizes of one store

On 2026-12-20, `garage bucket info lawc-raw` said `Size: 65.0 GB (60.5 GiB)` and `Objects: 222867`, while the dataset's `refer` was 10.8 GB. Garage counts objects as uploaded; the blocks are zstd-compressed on disk. Its count reads about six times the disk use, so 100 GiB of disk is about 600 GB as Garage counts it, 30 to 45 days of backfill at the rate of 2026-12-18 to 2026-12-20.

## 3. The layout capacity is a weight

`GARAGE_CAPACITY_BYTES` (10 GiB, assigned by `deploy/garage/init.py` only at layout version 0) spreads partitions; it limits nothing. A throwaway node stored 10 MiB under a 1 MiB capacity with every PUT 200, and applying a new capacity moved no data. After the move, `garage layout assign -c 100G <node>` and `garage layout apply --version 2` make `layout show` match the cap.

## 4. A full data_dir

Tested on tmpfs with a throwaway `dxflrs/garage:v2.6.0`: PUTs of 1 MiB and 2 MiB got 503 ServiceUnavailable (no space left on device); PUTs of 3 MiB or more got no answer. With a 60 s read timeout and 3 attempts (`src/lawc/blobstore/s3.py`), each such document costs about three minutes. A bucket quota refuses with 403 AccessDenied, but counts the inflated size. The same test over NFS against the real dataset (refquota 64 MiB, production `garage.toml`) split the same way, with the cutoff between 3 and 5 MiB: 1 to 3 MiB got 503 in about 0.1 s ("Quota exceeded", os error 122), 5 MiB and 20 MiB no response in 90 s. So the home server's "Garage store nearly full" alert warns at 20% free, not 15%. The first NFS attempts reused one random file for every PUT, which Garage deduplicated: a fill test needs fresh content per object.

## 5. Docs changed

`docs/operations.md`: §9 (the capacity is a weight), §10 intro (swift, unencrypted, accepted risk), §10.1 (what the W30 refused-PUT test shows), new §10.7 (the cap, the two sizes, the full store, the alert). No file under `deploy/` changed.

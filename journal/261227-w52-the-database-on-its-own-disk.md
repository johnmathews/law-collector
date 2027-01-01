# Docs for the database on its own disk

> Purpose: record what changed for this project when Postgres moved to a second disk, and what the docs had wrong because of it.

## 1. What happened

The EU backfill needs room, and the VM's system disk had 29 GB free. On 2026-12-27 Postgres's data moved to a second virtual disk on the NAS's SSD pool: 118 GB, 90 GB free. Nothing in this repository changed for it, because the disk is mounted over the same volume.

## 2. What it means for the app

- **More room.** A backfill may use about 75 GB before the 15 GB floor. It was 14 GB.
- **The database now depends on the NAS.** Before, only Garage's blocks did, and the API served without them. Now the VM does not start without the NAS, and database queries wait while it is away.
- **The health check does not show it.** `/healthz` does not read the database. It stays green while requests hang.

## 3. What the docs had wrong

- **The backup test** downloaded the volume's directory from the system disk. That directory is empty now.
- **Every space check** read `/`, where the database no longer is.
- **No alert read the new disk.** The existing one reads `/`. The home server got a second one the same evening.
- **The boot section** said that Postgres and the API serve while the NAS is still starting.

## 4. Still open

- A real restart of the NAS has not been tried.
- The old copy of the database stays on the system disk until the owner releases it.

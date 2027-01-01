# ADR-0004: Garage stores raw snapshots, content-addressed and written once

**Status:** Accepted. **Date:** 2026-12-14. **Deciders:** the owner.

> Purpose
>
> Records where law-collector keeps the original bytes of every document it downloads, and why Garage.

## 1. Context

law-collector keeps every file a source serves, exactly as served. These raw snapshots are evidence: each API response cites the SHA-256 of the original, parsers can be replayed against them, and the repair agent's incident bundles are built from them. There will be millions of XML and ZIP files, and Postgres is a poor place to keep large blobs.

An object store fits. It is a server that keeps files ("objects") under keys and speaks the S3 API, the HTTP interface Amazon S3, Cloudflare R2 and most cloud storage use.

## 2. Decision

Use **Garage**, an open-source object store built for self-hosting on modest hardware. It ships as a single binary, speaks the S3 API, and has regular releases (v2.6.0 was current on 2026-12-14). Its licence is AGPLv3, and law-collector runs it unmodified.

- **Content-addressed keys:** `sha256/ab/cd/<hash>`, from the SHA-256 of the bytes. The same file is stored once, however often a source serves it.
- **Written once:** a write is skipped when the key exists, and nothing overwrites or deletes a snapshot. Since 2027-01-01 a damaged one is written over, with the bytes that its key names.
- **Plain S3 calls only,** so a cloud deployment points the same code at R2 or S3 by configuration.

## 3. Consequences

- Deduplication and immutability come from the key scheme. A snapshot's key proves its content.
- Garage is one more service to run and back up. M1 runs a single node with no replication, so the backup of its volume carries the durability (W18).
- AGPLv3 obligations arise only from modifying Garage and offering it as a service, which law-collector does not do.

## 4. Alternatives considered

- **MinIO:** the common default, but its community edition is archived. On 2026-12-14 the GitHub API returned `"archived": true` for `minio/minio`, last pushed 2026-04-24. Unmaintained storage under the evidence store is ruled out.
- **RustFS:** had no releases at the time of the decision.
- **SeaweedFS:** the runner-up, and the fallback if Garage maintenance stalls.
- **Files on a local disk:** no S3 API, so no path to the cloud without a rewrite.

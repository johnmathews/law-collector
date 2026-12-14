# ADR-0007: Change detection by a hash of normalised provision text

**Status:** Accepted. **Date:** 2026-12-14. **Deciders:** the owner.

> Purpose
>
> Records how law-collector decides that a law has changed, which decides what clients receive as a change event.

## 1. Context

Change events and webhooks are what clients pay for. A false "article 5 repealed" alert damages that trust, and two things produce false changes:

- **Metadata re-ingests.** Sources touch records without changing the text. EU research during discovery saw the GDPR base act re-ingested in CELLAR more than 25 times. A source's `lastModified` says that something was touched. It does not say what.
- **Broken parsers.** If a portal redesign blanks a field, a naive pipeline records mass deletions.

## 2. Decision

- A provision has **changed** when the SHA-256 of its normalised text differs from the hash of its previous version. Source timestamps decide only what to fetch, never what changed.
- The normalisation rules live in the pipeline code (W6) with tests.
- Change events are written only for runs whose health verdict is `publishable`. A run that fails its health checks is **quarantined**: raw data is kept, nothing is published, and the last good data keeps serving.
- A run in which the share of changed documents exceeds the source's threshold is held for review.

## 3. Consequences

- A metadata-only re-ingest emits zero change events.
- Changing the normalisation rules changes every hash. Such a change is a migration that recomputes hashes without emitting events.
- Quarantine delays a real change by up to a day when a run is held by mistake. That is the price of never publishing a false one.
- The M1 plan proves the claim end to end with injected faults on real recorded data (W20) before the change feed ships.

## 4. Alternatives considered

- **Source `lastModified`:** fires on every metadata re-ingest, as above.
- **Diffing whole documents:** catches the change but cannot say which article changed, and article-level change is the product.

# ADR-0006: An own document model on Akoma Ntoso concepts, with four kinds of date

**Status:** Accepted. **Date:** 2026-12-14. **Deciders:** the owner.

> Purpose
>
> Records how law-collector represents a law, its versions and its articles, and why each version carries four kinds of date.

## 1. Context

A version of a law has more than one date that matters, and discovery found sources that need each of them:

- On 2026-12-14 a CELLAR SPARQL query for recently modified consolidated acts returned future-dated consolidations, such as `02006L0112-20300701`, valid from 2030-07-01 and modified on 2026-12-11.
- The Netherlands closes old versions after the fact. For 2026-12-11, SRU listed 65 modified records against 50 added items in the event file, because an end date set on an existing version raises no event.

One `valid_from` column cannot represent either case.

Akoma Ntoso (AKN, the OASIS LegalDocML standard) is an XML format for legislation. Its vocabulary separates a **work** (the act itself, such as the GDPR) from an **expression** (one version of it, in one language, at a point in time).

## 2. Decision

law-collector keeps its own relational model in Postgres and borrows AKN's concepts:

- **work**, with one native key and aliases for every other identifier
- **expression**, one version in one language
- **provision**, an article or other unit, with a stable path
- **provision version**, deduplicated by content hash and linked to its predecessor

Each expression carries four kinds of date: **validity** (when the text is the law), **efficacy** (when it applies, where the source declares it separately), **publication** (with the gazette reference) and **observed** (when law-collector first saw it). A `source_declared` flag says whether the source stated the dates or law-collector inferred them. An `unapplied_effect` table exists from the start and stays empty in M1, because UK sources need it in M2. [Data model](../data-model.md) holds the details.

## 3. Consequences

- `as_of` queries select by validity, so a consolidation dated 2030 is stored in 2026 and served only for dates from 2030.
- The schema is heavier than one version table. It is also the costliest part to change later, which is why it is built first (W3) and its migrations are tested both ways.
- An AKN export stays possible.

## 4. Alternatives considered

- **Storing native AKN XML:** no M1 source serves AKN, so every document would need converting on the way in. Reconsider if clients ask for AKN output.
- **One date per version:** cannot hold either case above.

# ADR-0011: M1 collects the national Dutch gazettes and parliamentary papers only

**Status:** Accepted. **Date:** 2026-12-14. **Deciders:** the owner.

> Purpose
>
> Records which Dutch official publications M1 collects, and which it leaves out.

## 1. Context

The Dutch official-publications repository publishes national, provincial, municipal and water board gazettes, plus parliamentary papers, in one daily event file. On 2026-12-11 that file added these XML items:

| Collection | Items |
| --- | --- |
| `gmb` (Gemeenteblad, municipal) | 2,106 |
| `stcrt` (Staatscourant) | 249 |
| `prb` (provincial) | 129 |
| `wsb` (water boards) | 127 |
| `kst` (parliamentary papers) | 93 |
| `ah-tk` (parliamentary appendices) | 83 |
| `stb` (Staatsblad) | 5 |
| `trb` (Tractatenblad) | 4 |

Municipal gazettes were about three quarters of the roughly 2,860 items. Including them would roughly quadruple daily processing and storage.

## 2. Decision

M1 collects the national gazettes (Staatsblad `stb`, Staatscourant `stcrt`, Tractatenblad `trb`) and the parliamentary papers (`kst`, `ah-tk`, `h-tk`, `kv-tk`). Municipal, provincial and water board collections are excluded in the source's configuration, and the collector counts the items it skips in a metric.

## 3. Consequences

- Clients who need local regulations wait for a later source, tracked in [issue #6](https://github.com/johnmathews/law-collector/issues/6).
- Adding a collection later is configuration plus golden fixtures. The collector already reads the same event file.

## 4. Alternatives considered

- **Every collection, municipal included:** about four times the volume, for clients nobody has asked about yet.

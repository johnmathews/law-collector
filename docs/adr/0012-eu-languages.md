# ADR-0012: EU metadata in all 24 languages, full text in Dutch, English, German and French

**Status:** Accepted. **Date:** 2026-12-14. **Deciders:** the owner.

> Purpose
>
> Records which languages M1 collects for EU legislation and the Official Journal.

## 1. Context

The EU publishes its legislation and Official Journal in 24 official languages. Full text in every language is about six times the volume of four. Postgres full-text search also has no stemmer for seven of them (Bulgarian, Croatian, Czech, Latvian, Maltese, Slovak and Slovenian), which would get only exact-word matching.

## 2. Decision

- **Metadata in all 24 languages:** titles, identifiers, dates and relations.
- **Full text in four:** Dutch (`nl`), English (`en`), German (`de`) and French (`fr`), fetched as Formex and XHTML.

## 3. Consequences

- Clients can find any EU act in any official language, and read its text and search it in four.
- Postgres has a stemmer for each of the four, so search matches word forms in every full-text language.
- Adding a language is configuration plus a backfill through CELLAR SPARQL.

## 4. Alternatives considered

- **Full text in all 24:** about six times the volume, and seven languages without stemming.

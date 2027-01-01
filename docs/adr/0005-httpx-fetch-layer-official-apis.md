# ADR-0005: httpx behind an in-house fetch layer, official APIs only

**Status:** Accepted, superseded in part: the HTTP client by [ADR-0014](0014-httpx2-http-client.md), the rule on web pages by [ADR-0022](0022-web-pages-as-a-fallback.md). **Date:** 2026-12-14. **Deciders:** the owner.

> Purpose
>
> Records how collectors download documents, and the rule that they use official machine interfaces only.

## 1. Context

Both M1 websites block automated clients, as discovery measured on 2026-12-14:

- `https://eur-lex.europa.eu/robots.txt` answered a plain client with `HTTP 202`, an empty body and `x-amzn-waf-action: challenge`, an AWS WAF bot challenge.
- `wetten.overheid.nl` gave empty replies, then an "Even geduld - Wettenbank" challenge page on every path.

Getting past either would mean circumventing bot protection. Both sources publish official machine interfaces instead. The Netherlands has SRU search, daily event files and manifests with SHA-512 hashes. The EU has CELLAR: SPARQL, content negotiation and an ingestion feed. Collecting from these means fetching known URLs, with no link-following crawl.

## 2. Decision

Collectors use **httpx**, a Python HTTP client library with async support. It sends requests and returns responses. It does no crawling and no HTML parsing, and it has no notion of politeness, so law-collector wraps it in its own fetch layer, `lawc.fetch`, and every collector must go through that layer. The layer:

- applies a per-host rate limit, crawl delay and concurrency from the source's `source.toml`
- retries with jittered backoff and sends conditional GETs (ETag and Last-Modified)
- sends a default `Accept` header per source, because BWB SRU answers `HTTP 406` without one even though the body is valid
- identifies itself with an honest User-Agent and a contact address
- verifies declared hashes
- classifies a WAF challenge or a 403 as `blocked`, which is a different outcome from `gone`
- exports Prometheus metrics per host and status class

Collectors never scrape HTML. Self-healing switches between API routes and never falls back to scraping.

## 3. Consequences

- Politeness, retries and evidence hashing exist once, for every source.
- A blocked source backs off and raises an alert.
- A later source that only offers HTML needs a new ADR. Playwright or curl_cffi per collector are the noted options.

## 4. Alternatives considered

- **Scrapy and Crawlee:** crawling frameworks that find links, schedule pages and extract HTML. None of that is needed when every source is an API. Crawlee for Python was the runner-up, worth revisiting if more than a third of sources turn out HTML-only or bot-protected.
- **HTML scraping:** ruled out by the bot challenges above.

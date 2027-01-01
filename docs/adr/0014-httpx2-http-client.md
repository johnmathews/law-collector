# ADR-0014: The fetch layer uses httpx2, the maintained successor of httpx

**Status:** Accepted. Since 2027-01-01, [ADR-0022](0022-web-pages-as-a-fallback.md) replaces the rule on web pages that §2 repeats. **Date:** 2026-12-14. **Deciders:** the owner (on the lead engineer's recommendation, during W4). **Replaces:** the client choice in [ADR-0005](0005-httpx-fetch-layer-official-apis.md) §2. The rest of ADR-0005 stays in force.

> Purpose
>
> Records which Python HTTP client sits under the fetch layer, and why it changed from httpx to httpx2 while the fetch layer was built.

## 1. Context

[ADR-0005](0005-httpx-fetch-layer-official-apis.md) chose httpx as the HTTP client under `lawc.fetch`. Building the fetch layer (W4) turned up two facts:

- **httpx has a successor.** httpx2 is published from `github.com/pydantic/httpx2` by httpx's original author. It keeps the same API and the BSD licence and is marked Production/Stable. It has had 29 releases since May 2026, the latest on 2026-12-07. httpx itself is still marked Beta, at 0.29.0 (PyPI, checked 2026-12-14).
- **The API's own stack already needs it.** Starlette 1.10, under FastAPI ([ADR-0008](0008-api-fastapi-scalar-standard-webhooks.md)), deprecates httpx in its test client in favour of httpx2. Using httpx in the fetch layer would put two HTTP stacks in one image.

## 2. Decision

The fetch layer depends on **httpx2**, as a runtime dependency. Tests mock HTTP with httpx2's built-in `MockTransport`, passed into the `Fetcher`, rather than patching anything globally. respx, the usual mocking library for httpx, cannot mock httpx2 yet (its support pull requests were still open on 2026-12-14).

Everything else in ADR-0005 stands: official machine interfaces only, no scraping, and every collector goes through `lawc.fetch`.

## 3. Consequences

- One HTTP stack serves both the fetch layer and the API's tests.
- httpx2 is young and has one main steward. If it stalls, switching back to httpx is an import rename, because the API is the same.
- httpx2 uses the operating system's certificate store rather than certifi, so the image must ship `ca-certificates` (checked in W18).

## 4. Alternatives considered

- **Keep httpx:** it works, but it gets few releases, it is still Beta, and it would sit beside httpx2 in the same image.
- **aiohttp:** a different API, plus a second HTTP stack beside httpx2.

# ADR-0008: The API runs on FastAPI, with Scalar docs and Standard Webhooks

**Status:** Accepted. **Date:** 2026-12-14. **Deciders:** the owner.

> Purpose
>
> Records the framework the paid API is built with, how its reference documentation is served, and how webhooks are signed.

## 1. Context

law-collector sells its data through an API, and the owner called its documentation essential. Clients such as compliance teams want to hear about changes as they happen, so the API also pushes change events to client URLs as webhooks.

## 2. Decision

- **FastAPI** is a Python web framework that reads the type annotations on each endpoint and generates an OpenAPI description from them. The API lives under `/v1`. CI exports `openapi.json` and fails if it does not build.
- **Scalar** is an open-source viewer that turns an OpenAPI file into an interactive reference page, listing endpoints, schemas and examples, with a panel to try requests. It is served at `/docs`. Its JavaScript and CSS ship inside the image, with no CDN, so the page works without third-party requests and its version is pinned.
- **Standard Webhooks** is an open specification for signing and delivering webhooks, with libraries in many languages. Each delivery carries `webhook-id`, `webhook-timestamp` and `webhook-signature` headers. law-collector signs with **ed25519**, an asymmetric scheme: clients verify with a public key, and only law-collector holds the signing key. Deliveries run as procrastinate jobs ([ADR-0003](0003-procrastinate-job-queue.md)) with retries over about three days.

## 3. Consequences

- The reference documentation comes from the code, so it cannot drift from the endpoints.
- Clients verify webhooks with an existing library instead of hand-written HMAC code.
- law-collector owns its delivery code: retries, idempotency and disabling endpoints that keep failing.
- This ADR records three choices. Replacing one of them supersedes this ADR in part.

## 4. Alternatives considered

- **Litestar:** the discovery runner-up for the framework. Nothing in M1 favours it over FastAPI.
- **Redoc:** the runner-up reference viewer.
- **Svix:** a webhook delivery service. Not needed at M1 volume.

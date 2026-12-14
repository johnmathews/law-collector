# ADR-0003: procrastinate runs jobs and schedules in Postgres

**Status:** Accepted. **Date:** 2026-12-14. **Deciders:** the owner.

> Purpose
>
> Records how law-collector schedules its daily runs and runs background work.

## 1. Context

Each source runs once a day, and some work happens in the background: webhook deliveries, backfills and repair sessions. That needs a job queue (a list of work waiting for a worker), a scheduler for periodic jobs, retries, and a lock so two runs of one source never overlap. Postgres is already in the stack.

## 2. Decision

Use **procrastinate**, a Python library that keeps jobs in a Postgres table. Workers pick jobs from that table, and Postgres notifies them when a new job arrives, so no polling loop is needed.

- One periodic job per source, daily, with a lock per source.
- Webhook deliveries ([ADR-0008](0008-api-fastapi-scalar-standard-webhooks.md)) run as jobs with retries and backoff.
- Run records in the `run` table carry what happened, for the dashboard and the health checks.

Discovery confirmed procrastinate 3.12.0 as the current release on 2026-12-14.

## 3. Consequences

- No separate message broker to run, monitor or back up. The queue sits in the same database backup as the data.
- A Postgres-backed queue handles M1's volume, which is thousands of documents a day. A volume many times larger would need a second look.
- procrastinate has no workflow UI. Run records and Grafana show what ran.

## 4. Alternatives considered

- **Temporal:** durable workflows with a UI, but it needs its own server and database. Heavy to run for daily batch jobs.
- **Celery:** needs a separate broker such as Redis or RabbitMQ.
- **APScheduler 4:** still in alpha.
- **Hatchet Lite:** the discovery runner-up. It becomes worth it if M1 grows many multi-step workflows or needs a workflow UI.

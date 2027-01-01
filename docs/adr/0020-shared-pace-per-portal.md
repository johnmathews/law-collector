# ADR-0020: Every process keeps one pace per portal, in Postgres

**Status:** Accepted. **Date:** 2026-12-28. **Deciders:** the owner, on the design in [request rates per portal](../specs/261228-request-rates.md).

> Purpose
>
> Records why the request rate of a portal lives in the database, and who may raise it. How it
> works in detail is in [the fetch layer](../fetch-layer.md#3-host-policy-and-pace).

## 1. Context

Each run paced itself from its own `source.toml`. That had three problems:

- **A new rate needed a release,** and a running backfill of two days never saw it.
- **Two processes added up.** A backfill container and the worker could ask one portal at twice the
  rate.
- **A bot check stopped one run only.** The next one asked again. On 2026-12-19 the EU portal
  answered a run with a bot check, and the cause is still unknown.

## 2. Decision

**One row per host in Postgres holds the pace, and a process takes its turn from it before every
request.** One `UPDATE` succeeds when the host is open, no pause runs, and the gap since the last
request of any process is over. Postgres's clock decides.

- **`source.toml` keeps the start rate and a ceiling.** The database can hold any rate up to the
  ceiling. A wrong value counts as the start rate.
- **A refusal closes the host for every process.** Only the owner opens it, with `lawc rates open`.
- **Only the owner raises a rate,** one step of at most 25% at a time. A step is a trial until it has
  collected for 24 hours with no sign of strain. A sign takes the rate back by itself.
- **Without the database, no request goes out.** The process tries again for 10 minutes, and then
  the run stops.

## 3. Alternatives

| Alternative | Why not |
| --- | --- |
| Each process rereads a setting every few seconds | processes still add up, and a stop arrives late |
| One gateway service sends every request | a new service to run, and it has to open the encrypted traffic |
| One run at a time per portal | a backfill of days would hold up the daily runs |
| The program raises the rate by itself | the owner wants to approve each step first, and automatic steps later |

## 4. Consequences

- Each request costs two short transactions: the turn and the record.
- Requests are evenly spaced. The burst of two on the Dutch document server is gone.
- A run needs Postgres while it collects. It already did, to stage what it finds.
- A higher ceiling is a pull request with the evidence in it.

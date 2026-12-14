# ADR-0010: The repair agent has a hard budget cap of $50 a month

**Status:** Accepted. **Date:** 2026-12-14. **Deciders:** the owner.

> Purpose
>
> Records how much the repair agent may spend, and what happens when it reaches the limit.

## 1. Context

Each repair session ([ADR-0009](0009-repair-agent-agent-sdk-owned-container.md)) spends Anthropic API tokens. A source that flaps, or an agent stuck in a loop, could spend without limit, and nobody would notice before the invoice.

## 2. Decision

- A hard cap of **$50 a month** for the repair agent, plus a cap per session.
- Spending is recorded in Postgres and checked before each session starts. A session that would exceed the monthly cap does not start.
- Reaching the cap raises a Pushover alert through a Grafana rule on the budget metric.

## 3. Consequences

- When the budget is spent, new incidents wait as `unhealed` and alert the owner, who fixes them by hand or raises the cap.
- Changing the amount is a configuration change, recorded in a new ADR that supersedes this one.

## 4. Alternatives considered

None were weighed. The owner set the amount.

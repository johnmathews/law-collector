# ADR-0021: Only a small gate may use Docker, and it starts the repair agent's containers

**Status:** Accepted. **Date:** 2026-12-29. **Deciders:** the owner, who chose from four options and approved [the design](../specs/261229-agent-gate.md).

> Purpose
>
> Records how the repair agent gets its containers in production, and why the worker has no access to
> Docker. The details are in the design.

## 1. Context

A repair session runs in containers ([ADR-0015](0015-repair-agent-sandbox.md)), and something has to
start them. Until now the worker called `docker run`. In production it had no access to Docker, so the
agent could not run.

Whoever may use Docker's socket is as good as root on the server: one container that mounts the disk is
enough. The worker reads documents and pages from the internet all day, and holds the database's and the
object store's credentials.

## 2. Decision

**A separate service, the agent gate, is the only one with Docker's socket. It accepts two requests,
`repair` and `replay`, and decides everything about the containers itself.**

- **It has no network, no secret and no database,** and a user of its own.
- **It keeps its own count of the month's money.** The cap holds even when the worker's database says
  that nothing was spent.
- **It removes every container of a session,** also after the worker or the gate itself was killed.
- **It is in a Compose file of its own.** Without that file the stack is what it was.

## 3. Alternatives

| Alternative | Why not |
| --- | --- |
| Docker's socket in the worker | whoever takes over the worker owns the server |
| A ready-made socket proxy that filters Docker's API | it filters by address, not by content: who may create a container may create one that mounts the disk |
| Docker without root | a second Docker to run and update, and the worker could still start any container and spend without limit |
| Podman, or virtual machines per session | the same question of who may start them, and new tools to run. gVisor can be added inside Docker later |

## 4. Consequences

- One more service, of about 30 MB while it waits.
- Whoever takes over the gate still owns the server. So a change to `lawc.healer.gate`, `containers`,
  `ledger` or `wire` needs a review with that in mind.
- The gate and the worker each count the money. The higher count decides.
- The files of a session go over a socket instead of a shared folder.

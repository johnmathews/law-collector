# ADR-0015: The repair agent's sandbox: a runner with no network, a proxy per session, and a stdio tool channel

**Status:** Accepted. **Date:** 2026-12-14; revised the same day after a security review (the request-head checks and allowlists in §2.2, the in-flight spend in §2.4). **Deciders:** the lead engineer, building W11 within [ADR-0009](0009-repair-agent-agent-sdk-owned-container.md) and [ADR-0010](0010-agent-budget-cap.md), which stay in force.

> Purpose
>
> Records how the repair agent's sandbox is built: how the agent's container is cut off
> from the network, how its API calls reach Anthropic without it holding the key, how its
> tools reach the host, and where the budget is enforced. The operating details are in
> [the repair agent](../repair-agent.md).

## 1. Context

[ADR-0009](0009-repair-agent-agent-sdk-owned-container.md) decided that the repair agent
runs on the Claude Agent SDK in a container law-collector owns, behind an egress proxy that
allows only `api.anthropic.com` and adds the API key. [ADR-0010](0010-agent-budget-cap.md)
capped its spend at $50 a month. W11 had to turn those into a working boundary, and found:

- **The agent reads attacker-controllable text** (F5): a page served by a source, or a
  page someone planted where a source points. It may follow instructions hidden in it.
  Whatever the agent can reach, a hostile page can try to reach through it.
- **The Agent SDK is Claude Code packaged as a library.** The Python package
  `claude-agent-sdk` ships the Claude Code command-line program inside it and drives it as
  a child process. A spike on 2026-12-14 (SDK 0.2.193, Claude Code 2.1.346) ran it with no
  network, a read-only root filesystem and a non-root user, against a stub model server
  named by `ANTHROPIC_BASE_URL`. It worked. Every request was `POST /v1/messages?beta=true`,
  the key went out as an `x-api-key` header, and every tool it declared was a plain custom
  tool.
- **The Messages API has server-side tools.** Web search and web fetch run on Anthropic's
  servers. A request that declares them lets the model fetch any URL, so a proxy that only
  checks the destination host would still let the agent reach the whole internet through
  `api.anthropic.com`.
- **A limit enforced inside the agent's container is advisory.** The SDK's own
  `max_budget_usd` runs in the same container as the code the agent writes, and a
  hijacked agent can send API requests without it.
- **Docker Desktop on macOS runs containers in a virtual machine.** A unix socket in a
  folder shared from the Mac does not connect across that boundary, and local development
  runs there.

## 2. Decision

### 2.1 The runner has no network at all

The agent's container, the **runner**, starts with `--network none`: its only network
interface is loopback. It has no route, no DNS resolver and no gateway. Inside it, a small
relay listens on `127.0.0.1:8080` and forwards each connection to a unix socket on a Docker
volume that only the runner and its proxy mount. `ANTHROPIC_BASE_URL` is
`http://127.0.0.1:8080`, and `ANTHROPIC_API_KEY` holds a placeholder, because the SDK needs
a value.

The runner also runs with a read-only root filesystem, as a non-root user, with every Linux
capability dropped, `no-new-privileges`, and limits on processes, memory and CPU. The
incident bundle is mounted read-only; the scratch workspace is a size-limited in-memory
filesystem (tmpfs), so no host folder is writable from inside.

The agent gets Claude Code's file tools only (read, search, edit, write) with a guard that
keeps reads to the bundle and the workspace and writes to the workspace. It gets no shell,
no web tools and no sub-agents, loads no settings files, and has one tool server, law-collector's.

### 2.2 One egress proxy per session, holding the key

Each session starts its own **egress proxy** container, written in Python's standard library
(no dependencies). It is the only holder of the API key, which it reads from a file the host
mounts read-only; the process that launches sessions passes the file's path and never reads
the key. The proxy:

- forwards to one fixed destination, `api.anthropic.com:443`, over TLS with certificate
  checks. Nothing in a request can change the destination.
- forwards only `POST /v1/messages` and `POST /v1/messages/count_tokens`. It refuses
  `CONNECT`, absolute URLs, a `Host` header naming any other host, and every other path.
- refuses a request head with any control character (a bare CR or LF included), a
  header name that is not an HTTP token, or a repeated header that must be single. A
  bare CR or LF passed on would let a request end its head early on the upstream
  connection and carry a second request, with the key and without the checks.
- writes the upstream head itself, with only an allowlist of the client's headers
  (`anthropic-version`, `anthropic-beta`, `accept`, `user-agent`, `x-stainless-*`), each
  checked; an `anthropic-beta` value outside the list Claude Code is seen to send is
  refused. The client's credentials and every other header are dropped, and the key added.
- reads each request body and refuses any top-level field outside an allowlist (the
  fields Claude Code is seen to send, plus `tool_choice`, `stop_sequences` and
  `cache_control`), server-side tools, images and documents from URLs or uploaded files,
  and any model but the session's own, which must be one it has a price for.
- reads the token usage in each response, prices it, and refuses a request whose worst
  case would take the session past its cap.
- logs every request to stdout. Every line carries the amount committed: the spend so far
  plus the worst case of every request in flight. A request is logged as admitted, at
  its worst case, before any of it goes upstream.

### 2.3 The tool channel is the runner's standard input and output

The host starts the runner with `docker run -i` and keeps its standard input and output.
They carry one JSON object per line: the runner asks for `fetch_page` and `propose_patch`,
the host answers. Nothing else in the runner can reach the host: no socket, no port, no
shared writable folder.

`fetch_page` runs on the host, through the fetch layer, with only the incident source's
host policies, and returns the page wrapped as untrusted data. `propose_patch` is checked on
the host. `replay` runs inside the runner, because it executes the code the agent wrote.

### 2.4 The budget is reserved in Postgres before a session starts

A session reserves its whole per-session cap in the `agent_session` table before any
container starts. It is refused, and the alert gauge `lawc_healer_agent_budget_exhausted`
set to 1, when this month's spend plus that cap would exceed the monthly cap. The proxy
enforces the per-session cap from outside the runner.

When the session ends, however it ends, the host kills the proxy, reads the committed
amount on the last line of its log, and only then removes the containers and the volume
(the removal runs even if the read fails). The reservation is replaced by that amount:
the metered spend after a clean end, plus the worst case of any request in flight when a
session is stopped at its timeout, after an error or with a dead proxy. If the log cannot
be read, the whole cap is charged. So the spend is never under-counted.

## 3. Consequences

- The agent can still be hijacked by a page. What it can then do is bounded: read the
  bundle, spend at most one session's cap, fetch pages from the incident source's own
  hosts, and propose a patch to that source's collector, which CI and the owner review
  (ADR-0009).
- Each session starts two containers and a volume and removes them after, a second or two
  of overhead.
- **The process that runs sessions needs the Docker daemon**, which is root-equivalent on
  the host. [ADR-0021](0021-agent-gate.md) decides who gets it: a small gate, and never the
  worker. It also changes the end of a session (section 2): the proxy is stopped, not
  killed, and writes its total as its last line.
- The bundle path and the key file path are paths on the Docker host. The gate has
  its folder at the same path in its container and on the host, and the worker sends it the
  bundle (ADR-0021).
- The per-session cap holds from outside the runner, at the price of stopping a session
  early: the proxy refuses a request once its worst-case cost would cross the cap, before
  the real cost is known.
- Prices live in a table in the proxy. A new model needs an entry, and until it has one
  the proxy refuses it.
- The betas and body fields are allowlists taken from the Agent SDK's real traffic. An
  SDK upgrade that sends a new beta or field is refused until someone reviews it and adds
  it; the end-to-end sandbox test fails until then, so it cannot slip in unnoticed.
- A session stopped mid-request is charged that request's worst case, at least $0.32 at
  Opus prices (its 16,000 tokens of output) plus $0.004 to $0.008 per kilobyte of
  conversation, more than it probably cost. Over-charging a rare abnormal end is
  the price of never under-counting.
- The runner image carries the Claude Code program (about 150 MB) and law-collector's
  dependencies, so the replay can run inside the sandbox.
- The kill criterion "the Agent SDK cannot run under a credential-injecting proxy" (plan
  §3) did not trigger: a test runs a full session through the proxy against a stub model
  server.

## 4. Alternatives considered

- **An internal Docker network shared by the runner and the proxy** (the plan's example):
  it isolates well, but it still gives the runner a DNS resolver and a gateway address on
  the host's bridge, whose behaviour depends on the Docker version and the host's firewall.
  With no network there is nothing of the kind to check.
- **A forward proxy (`HTTPS_PROXY` and `CONNECT`)**: the TLS session would run end to end
  from the runner to Anthropic, so the proxy could not add the key without intercepting
  TLS, and the runner would have to hold the key.
- **nginx or Envoy as the proxy**: both can add a header, but refusing server-side tools
  and metering tokens means reading request and response bodies, which needs their
  scripting modules: a second runtime to audit for about the same amount of code.
- **One long-running proxy for all sessions** (a Compose service): it would need a
  per-session identity and an admin channel to attribute spend to sessions. A proxy per
  session gets both for free and takes the key away when the session ends.
- **A unix socket shared with the host for the tools**: it does not work on Docker Desktop
  for macOS, and it is one more path into the host. Standard input and output belong to
  the one host process that started the session.
- **Running replay on the host**: it would run the agent's code outside the sandbox.
- **The SDK's `max_budget_usd` as the per-session cap**: it is enforced inside the
  container the agent controls. It is still set, as a second, softer limit.
- **A denylist of headers and body fields** (the first version of this decision): every
  field or header Anthropic adds later would pass until someone noticed it. An allowlist
  fails closed.
- **The highest committed amount in the log**, instead of the last: it never
  under-counts either, but it charges every session the peak of its in-flight worst
  cases (at least one request's, $0.32 or more), even after a clean end. The last line is
  the final state, because the proxy logs every change to the amounts at once.
- **Charging the whole reservation whenever a session ends abnormally**: simple, but it
  charges a timeout with nothing in flight $5 instead of what it spent.
- **Claude Managed Agents**: rejected by ADR-0009.

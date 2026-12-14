# ADR-0009: The repair agent runs on the Claude Agent SDK in an owned container

**Status:** Accepted. **Date:** 2026-12-14. **Deciders:** the owner.

> Purpose
>
> Records where the self-healing repair agent runs, what it can reach, and what it can change.

## 1. Context

When a source changes its format, an LLM agent investigates the failure and proposes a fix to the collector. The owner sees this capability as core, long-term product value, and wants it built in-house.

The agent reads pages from the internet, and a page can carry prompt injection. An agent that holds secrets, reads untrusted content and can push code combines all three conditions of the "lethal trifecta". Hosted agent sandboxes do not close this by default: on 2026-12-14 the Claude Managed Agents documentation stated that omitting the network setting gives `unrestricted` networking, and that the toolset policy defaults to `always_allow`. Least privilege has to be designed in.

## 2. Decision

The agent runs on the **Claude Agent SDK**, Anthropic's library for agents that call tools in a loop, inside a container the project owns.

- The container runs as a non-root user with a read-only root filesystem. The incident bundle is mounted read-only, beside a scratch workspace.
- Its only network route is an egress proxy that allows `api.anthropic.com` alone and injects the API key. The container holds no API key, no GitHub token and no other secret.
- Page content reaches the agent through a host-side `fetch_page` tool, limited to the incident source's hosts and marked as data.
- The agent's output is a patch and an evidence report. Host code opens the pull request through a GitHub App. CI replays the golden fixtures, and the owner approves every fix.

## 3. Consequences

- A hijacked agent can produce at most a bad patch, which CI and the owner review. It cannot merge, deploy or leak a credential.
- The proxy and the container are infrastructure to build and test (W11). If the Agent SDK cannot run behind a credential-injecting proxy, the runtime is re-decided before W12.
- LLM scraper repair is reportedly right 55 to 68% of the time, with about a quarter of fixes silently wrong (from a search summary of an unread preprint). Human approval stays until the agent's own record justifies more autonomy.

## 4. Alternatives considered

- **Claude Managed Agents:** rejected because the owner wants the capability in-house.
- **The home-server LLM gateway:** its subscription terms do not cover a service's automated use.

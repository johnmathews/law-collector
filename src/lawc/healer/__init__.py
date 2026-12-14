"""The healer's repair agent: its sandbox, its budget and its host-side tools (W11).

- `lawc.healer.sandbox`: one egress proxy and one runner container per session, and
  `run_budgeted_session`, which puts the kill switch and the budget in front of them.
- `lawc.healer.budget`: the monthly cap, reserved in Postgres before each session, and
  the `lawc_healer_agent_budget_exhausted` gauge.
- `lawc.healer.tools`: `fetch_page` and `propose_patch`, answered on the host.

docs/repair-agent.md explains the design and its threat model; ADR-0015 records it. W12
builds the incidents and bundles that feed a session, and the pull requests after it.
"""

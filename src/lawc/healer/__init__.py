"""The healer's repair agent: its sandbox, its budget and its host-side tools (W11).

- `lawc.healer.sandbox`: the worker's side of a session. It asks the agent gate for the
  containers; `run_budgeted_session` puts the kill switch and the budget in front.
- `lawc.healer.gate`: the agent gate, the only process with access to Docker (ADR-0021). It is
  a program of its own with `containers` (what it starts), `ledger` (its count of the money)
  and `wire` (the messages); it imports no database, HTTP or collector code.
- `lawc.healer.budget`: the monthly cap, reserved in Postgres before each session, and
  the `lawc_healer_agent_budget_exhausted` gauge.
- `lawc.healer.tools`: `fetch_page`, `propose_patch` and `report_findings`, answered on the host.

docs/repair-agent.md explains the design and its threat model; ADR-0015 and ADR-0021 record it. W12
builds the incidents and bundles that feed a session, and the pull requests after it.
"""

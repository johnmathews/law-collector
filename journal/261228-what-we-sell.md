# 2026-12-28: what we sell, written down

**Why:** the product's main value was not stated as a priority anywhere an agent or a new
contributor would read first. The README described what the system does, not why customers pay.

**Decision:** customers pay for reliability. We are the one place that handles the
complexity of many document sources and hides it behind a stable API with service
guarantees. The scope grows from Dutch and EU law to law worldwide, then to other public
documents: press releases, terms and conditions, warranty documents and consultation papers.

**Where it lives:** "What we sell" at the top of `README.md`, and "What we sell (read this
first)" at the top of `CLAUDE.md`, which also sets the working rules that follow from it:
dependability before features, never publish what the health checks have not passed, and
keep source-specific complexity inside collectors.

**Still open:** the product name. "law-collector" is a working name, and it no longer fits a
scope wider than law.

# law-collector documentation

**Status:** active. **Last updated:** 2027-01-02. **Last verified:** 2026-12-17 ([the docs gates](../.github/workflows/docs.yml)). **Supersedes:** none.

> Purpose
>
> The index of law-collector's documentation: what each document is for, which ones
> to trust for what, and the CI gates that keep them honest.

## 1. Start here

- [Decisions in force](adr/in-force.md): what is decided now, by topic, with links to
  the ADRs. Read it first for any "why is it built this way?" question.
- [Architecture](architecture.md): components, data flow, the self-healing loop and
  cloud portability.
- [Data model](data-model.md): works, expressions, provisions, the four kinds of date
  and provenance.
- [Onboarding a new source](sources/README.md): the checklist for assessing and
  building a collector for a new portal.
- [NL consolidated legislation (BWB)](sources/nl-bwb.md): the `nl_bwb` collector:
  BWB concepts, event files, SRU and manifests, routes and backfill, the toestand
  parser, golden fixtures and health baselines.
- [NL national gazettes and parliamentary papers](sources/nl-op.md): the `nl_op`
  collector: the seven national collections, event files and SRU day slices,
  withdrawals, how a publication becomes provisions, golden fixtures and health
  baselines.
- [EU legislation and the Official Journal (CELLAR)](sources/eu-cellar.md): the
  `eu_cellar` collector: FRBR, CELEX, ELI, OJ L and C and consolidations, the
  ingestion feed and SPARQL sweep, Formex and XHTML to provisions, golden fixtures and
  health baselines.
- [The FCA Handbook](sources/uk-fca-handbook.md): the `uk_fca_handbook` source, which
  only keeps daily copies: the FCA's terms, its API, what a copy costs, and how to
  delete everything.
- [GOV.UK](sources/uk-govuk.md): the `uk_govuk` source, which only keeps daily copies:
  the chosen document types and their files, GOV.UK's search and content API, what a
  copy costs, and how the first one is made.
- [Fetch layer and raw snapshot store](fetch-layer.md): how collectors download
  documents, what each fetch outcome means, and how raw bytes are stored.
- [Collector framework, runs and scheduling](collectors.md): the collector contract,
  `source.toml`, golden fixtures and replay, what a run records, the per-source locks,
  and the `lawc` command.
- [Pipeline](pipeline.md): how a run is staged, judged and published; what counts
  as a change; alignment and renumbering; the change events' kinds and payload;
  quarantine, held runs and `lawc release`; tombstones.
- [Health checks, metrics and alerts](health.md): how a run's verdict is decided (signals,
  the 28-day baseline, the order of the rules), triage, the metrics, the Grafana alert
  rules that page the owner, and the dashboards, with that of
  [the machine, the database and the job queue](health.md#74-the-machine-the-database-and-the-job-queue).
- [The daily email](daily-email.md): what it says, when a problem counts as resolved, how it
  is sent and tried again, its settings, and `lawc digest preview`.
- [API](api.md): API keys and how they are checked, daily quotas, `api_usage` and the
  rate-limit headers, the problem-details errors, provenance, the data endpoints
  (coverage, works as of a date, versions, provisions, diffs with a redline, the change
  feed and its cursor, publications, search), the Scalar reference at `/docs`, and the
  `lawc keys` command.
- [API guides](api.md#81-the-guides-at-guides): the client-facing guides site in
  `docs-site/`, served at `/guides`: how it is built, checked and served
  ([ADR-0016](adr/0016-guides-site.md)).
- [Terms of service, draft](legal/terms-of-service-draft.md): a draft for legal review,
  not in force: no warranty, the liability cap, attribution duties, keys, quotas and
  acceptable use, with the open questions for the lawyer.
- [Landing page](landing-page.md): the public pages at `/`, `/how-it-works` and
  `/updates`: their words in English and Dutch, how the server picks the language, how its action learns that the visitor is signed
  in, their headers and files, and how the updates page's figures are counted.
- [Subscriber web app](web-app.md): accounts and the `lawc accounts` command, sign-in
  and its throttling, sessions and their lifetimes, the cookie, the CSRF and `Origin`
  checks, the local demo account, the `/app/api` endpoints for keys, usage and watches,
  how the built app is served at `/app`, and the Vue app in `web/`: its screens, its two
  languages, the design system's tokens, the build and its checks
  ([ADR-0017](adr/0017-web-sign-in-server-side-sessions.md)).
- [Brand and design system](brand.md): the subscriber web app's look and voice, where
  the design system lives (`brand/design-system/`), its gate, and how a visual change
  starts as a mockup.
- [Watches and signed webhooks](webhooks.md): `/v1/watches`, how published change
  events become deliveries, Standard Webhooks `v2a` (ed25519) signing and verifying,
  retries over about three days, the per-watch bound and breaker that keep a failing
  receiver from holding up others, disabling, and the guard that keeps requests on the
  public internet.
- [The repair agent and its sandbox](repair-agent.md): how a repair session runs, the
  runner with no network and the egress proxy that alone holds the API key, the agent's
  tools and the tool channel, the budget and its alert, and the threat model; incidents
  and their states, the worker's triage and heal jobs, the host-judged replay, and the
  agent's pull requests through a GitHub App (with its setup steps).
- [The agent gate](specs/261229-agent-gate.md): how a session gets its containers without giving the
  worker access to Docker, and the two counts of the month's money
  ([ADR-0021](adr/0021-agent-gate.md)).
- [Change summaries](specs/270101-change-summaries.md): the design the owner approved on 2027-01-01. The classes of a
  change are built, the summaries are not.
- Law topics, approved on 2027-01-02. The job is built and switched off, and no customer sees topics yet: [how a law gets its topics](explainers/law-topics.md) in plain
  words, [the design](specs/270102-law-topics.md), and [the tests](research/law-topics.md) behind the choice of the model
  ([ADR-0024](adr/0024-law-topics-by-jev.md)).
- [Operations: the home server](operations.md): the production Compose file, deploys and
  upgrades, migrations, backups and a test restore, rotating keys, stopping a source,
  switching the repair agent on, the owner's steps, and Garage in one page.
- [Journal](../journal/): dated entries on what happened and why, starting with
  [discovery and the M1 plan](../journal/261214-discovery-and-m1-plan.md).

The M1 build plan is tracked in
[issue #9](https://github.com/johnmathews/law-collector/issues/9).

## 2. Which document to trust

| Type | Lives in | Kind | Authoritative for |
| --- | --- | --- | --- |
| ADR | `docs/adr/` | point-in-time | why one hard-to-reverse decision was made |
| Decisions in force | `docs/adr/in-force.md` | kept current by CI | nothing. It points at the ADRs. |
| Architecture, data model, guides | `docs/*.md`, `docs/sources/`, `docs/legal/` | living | how the system works now |
| Design | `docs/specs/` | living until it is built | what a feature will do, and what the owner decided about it |
| Research | `docs/research/` | living | what was measured, how, and how to count it again |
| Explainer | `docs/explainers/` | living | nothing. It teaches one idea and points at the documents that decide. |
| Journal | `journal/` | point-in-time | nothing. It records what happened. |
| Archived docs | `docs/archive/` | point-in-time | nothing. Each names the doc that replaced it. |

When documents disagree, the code wins on what runs, a living doc on what the system
does, and an ADR on why. A decision that changes gets a new ADR that supersedes the
old one. The old ADR stays.

## 3. Living docs carry a status stamp

The first paragraph under the title of every living doc is its stamp:

```markdown
**Status:** active. **Last updated:** 2026-12-14. **Last verified:** 2026-12-14 ([evidence](link)). **Covers:** `src/lawc/db/**`. **Supersedes:** none.
```

- **Last updated** changes whenever the prose changes.
- **Last verified** is the date the claims were last checked against the code or a
  running system, with one link to the evidence. Before the first check it reads
  `not yet — <reason>`, which expires 90 days after Last updated.
- **Covers** is optional. It lists the paths the doc describes. A commit to one of
  them after Last verified makes the doc due for re-verification. A doc without
  Covers, or with a `runtime:<name>` entry, falls due 365 days after verification.
- The stamp stays under 600 characters. Narrative belongs in the journal.

Docs under `docs/adr/`, `docs/rfc/`, `docs/archive/` and `journal/` are point-in-time
and carry no stamp.

## 4. CI gates

`.github/workflows/docs.yml` runs three checks on every pull request and every push
to `main`, code changes included. Each job also runs a known-bad fixture and fails if
that fixture passes. `docs-ok` is not a required check: a red docs gate shows on the PR
but does not block the merge. Only `ci-ok` does, and a docs-only change skips its code
legs.

| Job | Fails when |
| --- | --- |
| `docs-links` | a Markdown link points at a missing file or a missing `#anchor` |
| `docs-stamps` | a living doc's stamp is missing, unparseable, over budget or due |
| `docs-adr-digest` | an ADR is missing from `docs/adr/in-force.md`, is on it twice, or shares its number with another ADR file, or the digest cites an ADR that does not exist |
| `docs-ok` | any of the three above did not pass |

Run them locally from the repository root with `make docs-check`, which runs:

```bash
lychee --config lychee.toml --include-fragments --no-progress './**/*.md'
python3 scripts/check_doc_stamps.py
python3 scripts/check_adr_digest.py
```

`make check` runs only these for a docs-only change, and everything for any other.

Each prints `OK` on success. A failure prints one line per problem, with a code
(`S1`–`S11` for stamps, `D1`–`D5` for the digest) explained at the top of its script.

# Discovery and the M1 plan

> Purpose
>
> Records the start of law-collector on 2026-12-14: the owner's request and answers
> word for word, what discovery found about the sources and the stack, the decisions
> taken, and the M1 plan they produced. The ADRs hold each decision's reasoning. This
> entry holds the story of how they were reached.

## 1. The request

The owner's request, word for word:

> this is a new service we are going to design build and run on the home server.
> Eventually it will migrate to a cloud.
>
> We are going to collect law documents from official public websites and we are
> going to do this regularly. The service will monitor those laws for changes.
>
> It's a crawling and scraping service. It needs to be self healing and run
> autonomously, with good observability  and alerting if it encounters a problem it
> can't solve or needs attention.
>
> The portals we monitor and collect data from will be diverse. Different countries,
> languages, alphabets, organisational systems and meta data structures. When we
> onboard each portal we will assess and design a crawling and scraping approach for
> each portal, and if the portal is redesigned then the system needs to try and
> adjust and alert me to its adjustments. I need to be alerted if the system cannot
> self-heal or can only partially heal.
>
> An idea I have for self healing is having an agentic component to the service that
> can monitor results, investigate results that are not on trend, and recommend
> changes. If it works well we can let the llm be a judge and executor as well as
> researcher and reporter.
>
> Primarily this service will be exposed as a paid api service for diverse clients. A
> web front end for subscribers will be useful. Documentation of the api surface is
> essential.
>
> Ask me any other questions you have.i haven't decided on a name yet.

The repository held only a README and a `.gitignore` at commit `33ba74d`.

## 2. The owner's answers

The clarifying questions and the owner's answers, word for word:

1. **Which legal portals should the new law-collector service support first?** Two
   or three at launch is enough to prove the design works across different portal
   structures.
   - "EU (EUR-Lex), Netherlands, UK (legislation.gov.uk), Germany"
2. **Which kinds of law documents should law-collector collect?**
   - "Consolidated legislation, Official gazettes, Case law, Bills / parliament"
3. **When a portal changes and law-collector's LLM agent proposes a fix to its
   scraper, how much should the agent be allowed to do at launch?**
   - "Propose, I approve (Recommended)"
4. **Who are law-collector's likely paying API clients?** The answer shapes the
   output format and the API design.
   - "Legal-tech / AI builders, Compliance teams, Law firms / researchers, Not sure
     yet"
5. **Building 4 portals × 4 document types for law-collector at once would delay the
   first working version a long time. Which order should we build in?**
   - "Legislation first (Recommended) — 1) NL + EU consolidated legislation and
     gazettes, end to end with the API. 2) UK + DE. 3) Bills. 4) Case law last."
6. **How fresh does law-collector's data need to be?** This sets how often each
   portal is checked for changes.
   - "Daily (Recommended)"
7. **When should law-collector start charging API clients?**
   - "Later (Recommended) — API keys, usage metering and quotas, invite-only beta;
     Stripe once a client is ready to pay."
8. **The project folder is empty and isn't a git repo. Can I run git init and create
   a private GitHub repo under your johnmathews account, using 'law-collector' as
   the working name until you choose a real one?**
   - "Yes, private repo (Recommended)"

Context found without asking: the home server already runs Grafana alerting to a
Pushover contact point, Prometheus, Loki and Alloy, public exposure through a
Cloudflare Tunnel into Traefik, ghcr.io images pulled by What's Up Docker, and an LLM
gateway on the Infra VM.

## 3. What discovery found

Five research agents covered the NL sources, the EU sources, the UK and German
sources, the architecture options and the market. The findings that shaped M1:

- **The websites block automated clients, and the APIs are open.** EUR-Lex answered
  a plain client with an AWS WAF challenge (`HTTP 202`,
  `x-amzn-waf-action: challenge`). wetten.overheid.nl showed an "Even geduld"
  challenge page. Both sources have official machine interfaces that support daily
  change detection: NL SRU search, event files and SHA-512 manifests, and EU CELLAR
  SPARQL, content negotiation and an ingestion feed. Self-healing therefore means
  switching API routes, and never scraping.
- **A version needs four kinds of date.** CELLAR held consolidations valid from 2030,
  and the Netherlands closes old versions after the fact.
- **False changes are the biggest product risk.** CELLAR re-ingested the GDPR base
  act more than 25 times without changing its text, and a broken parser would
  report mass deletions. Nothing in the pipeline existed yet to observe it, so this
  stayed a suspected risk, to be proven in M1 (W20).
- **The repair agent reads untrusted pages.** Hosted agent sandboxes default to
  unrestricted networking, so least privilege has to be designed in.
- **Dutch gazettes withdraw items.** The event file for 2026-12-11 listed 18,227
  additions and 1,835 removals, and a removed item's XML returned 404 afterwards.
- **NL change detection needs two signals.** For 2026-12-11, SRU listed 65 modified
  records against 50 added events.
- **Source quirks.** BWB SRU returns `406` without an `Accept` header. The CELLAR
  feed keeps about 13 months, and its Atom ids are unfilled template text. EU
  identifiers break a fixed CELEX pattern.
- **MinIO's community edition is archived,** so the object store is Garage.
- **Licensing allows M1,** with attribution and takedown duties. Later milestones
  have blockers: UK case law needs a separate licence for AI use, German NeuRIS has
  no reuse licence until about 2028, and German federal case law disallows all
  crawling.
- **The NL API hosts disallow all crawling in `robots.txt`,** while the official
  handbook invites reuse. A letter to Logius will ask for written confirmation.
- **Search alone sells poorly.** Competitors price plain legal search from free to
  about €12 a month. No product reviewed sells NL plus EU law with article-level
  diffs, point-in-time text and filtered webhooks at a self-serve price, so the
  product sells change data. No buyer was interviewed.

## 4. Decisions

The owner accepted the proposed stack and settled the open questions on 2026-12-14.
Each decision has an ADR, and the [digest](../docs/adr/in-force.md) groups them.

| Decision | Chosen | ADR |
| --- | --- | --- |
| Language and tooling | Python 3.13, uv, ruff, mypy, pytest, coverage | [0001](../docs/adr/0001-python-and-uv-toolchain.md) |
| Database access | SQLAlchemy 2 async, Alembic, psycopg 3 | [0002](../docs/adr/0002-sqlalchemy-and-alembic.md) |
| Queue and scheduling | procrastinate in Postgres | [0003](../docs/adr/0003-procrastinate-job-queue.md) |
| Raw snapshots | Garage, content-addressed, written once | [0004](../docs/adr/0004-garage-raw-snapshots.md) |
| Fetching | httpx behind an in-house fetch layer, official APIs only | [0005](../docs/adr/0005-httpx-fetch-layer-official-apis.md) |
| Document model | Own model on Akoma Ntoso concepts, four kinds of date | [0006](../docs/adr/0006-document-model-four-date-kinds.md) |
| Change detection | Hash of normalised provision text | [0007](../docs/adr/0007-change-detection-content-hash.md) |
| API | FastAPI, Scalar, Standard Webhooks with ed25519 | [0008](../docs/adr/0008-api-fastapi-scalar-standard-webhooks.md) |
| Repair agent | Claude Agent SDK in an owned container, key-injecting proxy | [0009](../docs/adr/0009-repair-agent-agent-sdk-owned-container.md) |
| Agent budget | Hard cap of $50 a month | [0010](../docs/adr/0010-agent-budget-cap.md) |
| NL gazette scope | National gazettes and parliamentary papers | [0011](../docs/adr/0011-nl-gazette-scope-national.md) |
| EU languages | Metadata in 24, full text in nl, en, de, fr | [0012](../docs/adr/0012-eu-languages.md) |
| Package name | `lawc`, under the working name | [0013](../docs/adr/0013-package-name-lawc.md) |

Why the repair agent runs in-house: the owner sees it as an intrinsic, long-term part
of the product's value, so it runs on the Agent SDK in a container the project owns.
Claude Managed Agents and the home-server LLM gateway were both rejected on that
ground, and the gateway's subscription terms do not cover a service's use.

The owner also asked for plain explanations of the parts of the stack that are new to
them: Garage, httpx and Scalar. The ADRs and the architecture doc explain each one.

## 5. The M1 plan

M1 is the owner's first build step: NL and EU legislation and gazettes, end to end
with the API. The plan has 21 work units, built foundations first (W1 to W6), then
three lanes that can run in parallel (collectors, healing, API), then deployment and
a seven-day live soak on the home server. The owner approved it on 2026-12-14, and
[issue #9](https://github.com/johnmathews/law-collector/issues/9) tracks it.

M1 leaves out UK and German sources, bills beyond the Dutch parliamentary papers,
case law, municipal gazettes, billing, machine translation, embeddings and any cloud
deployment.

The plan stops if any of these happens:

- Logius refuses daily commercial harvesting of the NL APIs.
- The Publications Office's terms exclude reselling CELLAR content.
- The Agent SDK cannot run behind a credential-injecting proxy.
- The end-to-end check that broken parses publish no false changes cannot be made to
  pass.

Findings outside M1 became issues
[#1](https://github.com/johnmathews/law-collector/issues/1) to
[#8](https://github.com/johnmathews/law-collector/issues/8): the UK case-law licence,
NeuRIS licensing, UK unapplied effects, German federal sources, Postgres stemmer gaps,
municipal gazettes, buyer interviews and LLM repair accuracy.

## 6. Still open

- The product name and the public hostname.
- Which home-server VM or LXC hosts the stack.
- The answers from Logius and the EU Publications Office. They gate the public
  launch. The build goes ahead meanwhile.

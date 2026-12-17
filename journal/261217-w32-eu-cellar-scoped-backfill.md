# W32: the eu_cellar backfill scoped to what is in force and recent

> Purpose: record the owner's scope decision for the first EU backfill, the counts it
> rests on, how the three scoped routes are built and why, the guards against a cut
> answer, what a stopped backfill does today, the healer change it needed, and what was
> left for other units.

## 1. The decision

The existing backfill (`sparql`) selects the works of the three classes by
`cmr:lastModificationDate`, one day at a time. That is neither in force nor recent.
CELLAR re-ingested about 9,500 OJ acts on 2 and 3 December 2026; 1,396 of those have a
document dated before 2024-12-17 (the oldest 2023-08-28), so a two-year window of last
modifications takes them in. It also misses every act in force that CELLAR has not
modified in the window. A new route was needed.

Round 1 built "the consolidations in force plus two years of the OJ" as one route,
`sparql-scoped`. The owner then chose **everything in force**: the consolidations of
acts in force, the sector-3 acts in force that no consolidation covers, and two years of
the OJ. Round 2 built that as three routes, one per part. Round 3 (review) fixed the acts
part's complement, added `lawc count`, the two guards against a cut answer, and the
refusal of `lawc run` through a backfill-only route. Round 4 made the guards survivable:
a cut answer is asked again, the part is counted before its first page too, the OJ
window ends yesterday, and `lawc discover` refuses a backfill-only route.

## 2. The counts

`lawc count eu_cellar --from 2024-12-17 --to 2026-12-17` on 2026-12-17 at 14:54 UTC:
read-only COUNTs against the official endpoint, one per route with the pattern the route
sends and one of their union. Run it again on the VM before the backfill.

| Route | Works | Documents (3.9 a work) | At 2.3 s a document |
| --- | --- | --- | --- |
| `sparql-consolidated-in-force` | 15,220 (5,779 base acts) | 59,358 | 1.6 days |
| `sparql-acts-in-force` | 40,456 | 157,778 | 4.2 days |
| `sparql-oj-by-date`, 2024-12-17 to 2026-12-17 | 20,072 | 78,281 | 2.1 days |
| the three runs | 75,748 | 295,417 | 7.9 days |
| in two parts (the overlap) | 3,956 | 15,428 | 0.4 days |
| distinct | 71,792 | 279,989 | 7.5 days |

The owner's estimate was about 73,900 works, 288,000 documents and 7.7 days; round 2
counted 38,884 acts in force (74,149 works, 70,259 distinct) before the acts fix below
added 1,572. The same
OJ COUNT answered 20,045 and 20,072 within a minute, so the endpoint's answers drift by
a few dozen between requests; the counts are good to about 0.2%.

Other facts checked on the way: no consolidation with a CELEX carries an in-force flag
(all 33,401 have none); the base act's flag is `1` or `0` typed `xsd:boolean`; every OJ
act's `work_date_document` is an `xsd:date`; no OJ act is dated after 2026-12-17; 42,909
consolidations without a CELEX name 10,593 base acts, and no act in force has only such
consolidations (count 0).

**The acts fix (round 3).** Round 2's acts part left out every act in force that a
consolidation with a CELEX names as its base. But `classify` collects a consolidation
only with a CELEX, one base act with a CELEX and text in Dutch, English, German or French.
1,572 acts in force had CELEX consolidations, none of them collectable (essentially all
for want of text in the four languages; 1,573 have no such consolidation with text at
all, so the one-base rule adds about nothing): they were in neither part. The owner took
the fix: the `FILTER NOT EXISTS` now asks for a consolidation `classify` would collect,
with the CELEX, the single-base rule (one nested `FILTER NOT EXISTS`, so mirrored rather
than left as a follow-up) and the language and format test, built from the constants the
metadata query uses. Example, recorded as the ninth test candidate: Regulation (EU)
2015/830, whose one CELEX consolidation `02015R0830-20150529` is in Danish, Hungarian,
Polish, Portuguese and Swedish only. 38,884 + 1,572 = 40,456, the new count exactly.

**Two parts overlap by 3,956 works.** An OJ L act is a sector-3 act too: an OJ act in
force that no collected consolidation covers is in the acts part, and in the OJ part
when its document falls in the window (round 2 counted 3,890 with the first acts
pattern; 6,005 OJ acts were in the acts part then). Whichever route runs second fetches
the 3,956 again (about 15,400 documents, 0.4 days) and publishes them as `unchanged`. I kept the parts
independent rather than make one exclude the other: excluding all OJ acts from the acts
part would lose the 2,115 in force from before the window, and excluding the acts part's
works from the OJ part would make "two years of the OJ" depend on another part's
in-force test. Either is a one-pattern change if the 0.4 days matter more.

## 3. The design

- **One backfill route per part**: `sparql-consolidated-in-force`,
  `sparql-acts-in-force` and `sparql-oj-by-date`, named `sparql-<part name>` from
  `sparql.SCOPE` (`collector.SCOPED_ROUTES`). Each is a run of its own: a restart
  repeats one part only, each part is judged and published separately (no
  289,000-document publish), and the OJ part can run in date windows. The combined
  `sparql-scoped` route of round 1 is gone: three runs do the same work with smaller
  failures and publishes, and nothing needs one run of all three.
- **`Route.discover`** (default True) is the one field added to the contract. The scoped
  routes are `backfill=True, discover=False`; `discover` through one fails at once. Every
  other collector is unchanged.
- **Named parts.** `SCOPE` is a tuple of `ScopePart(name, description, where, windowed)`.
  `acts_in_force` is the complement of what `consolidated_in_force` collects among acts
  in force (section 2). One more part is one more entry, which gives it its route.
- **The window.** The in-force parts ignore it. A window of more than one day for them
  is logged as a warning and the run goes on; the docs and the CLI help say to give them
  one day (today). Not refused: the collector sees the window only after the run row
  exists, so a refusal would be a failed, quarantined run that triage acts on, not a
  usage error; a clean refusal belongs in `runs.service.check_arguments` with a second
  route flag, which seemed more than the case needs.
- **`lawc run` through a scoped route is refused** (round 3): `check_arguments` refuses a
  `discover=False` route for any run that is not a backfill, as a `ValueError` before the
  run row, so `lawc run eu_cellar --route sparql-acts-in-force` exits 2 and writes
  nothing. `--defer` now makes the same check before it queues, and `lawc discover`
  (round 4) before its first request.
- **`lawc count`** (round 3) replaces the scratch count script: `lawc count <source>
  [--route R ...] [--from D --to D]`, through the fetch layer with the collector's own
  `scope_count_query`. A collector opts in with the `CountsWorks` protocol in
  `collectors.base` (countable routes, `count_works`, its documents per work and
  seconds per document); a route or source that cannot count is a usage error.
- **One pager.** The sweep and every part build their pages with `_keyset_page` and
  page through `_pages` (key filter, `LIMIT 1000`, the stuck-key and 2,000-page stops).
  The sweep's query text is byte-identical to before W32.
- **Same references.** Each page goes through the existing `_references`; a test
  compares each route's references with the `sparql` backfill's field by field.
- **The sweep's query text** is pinned by a literal test (a fixed window and key),
  checked against the text saved before W32.
- **Tests on recorded answers.** Small queries recorded on 2026-12-17 through the fetch
  layer: each part limited (one `VALUES` line) to nine candidates that all have
  metadata and text, each part's first two pages of three, the candidates' metadata,
  and the four COUNTs. A test pins that the recorded queries are the ones the code
  builds.

## 3a. A cut answer (round 3)

Virtuoso answers a query that reaches its execution limit with HTTP 200 and the rows
found so far, flagged only in `X-SQL-State` (`S1TAT`) and `X-SQL-Message`. Read as a
whole page, a cut page shorter than 1,000 rows would end a part, or the sweep, silently.
Two guards:

- **The header.** `FetchResult` gained `headers` (the final response's, lower-cased;
  outside equality, hash and repr; never stored). The owner extended the footprint to
  `lawc.fetch` for it. The exception class does not decide how a failed discovery is
  triaged; the run's `fetch_outcomes` do (`health.signals`: errors and throttles make a
  quarantine transient, so it is retried). So a refused answer must count as `error`.
  Round 3 did that in the collector (`SourceHttp.refuse` moved the count from `ok` to
  `error`) and failed at once. Round 4: one bad answer would end a run of days, so it is
  asked again, and the retry the fetch layer already has fits: `Fetcher.fetch` (and
  `SourceHttp.get`) take `incomplete_if`, header names that make a 200 an `error`,
  retried like a `5xx` under the host's retry policy, on the injected clock (tests use
  `ManualClock`, so nothing sleeps). `refuse` is gone. Accounting: one fetch, one
  outcome, as for a `503` then `200`: cut then whole counts one `ok`; cut on all three
  tries counts one `error`, and `_sparql` raises `FetchFailedError` naming the attempts,
  state and message. It also makes the Prometheus `lawc_fetch_results_total` say `error`
  for such a fetch. CELLAR's retry base went from 1 s to 5 s (`source.toml`), so the
  pause is real: up to 5 s, then up to 10 s; it applies to its `5xx` too.
- **The counts.** A scoped route counts its part before its first page (a count that
  cannot run fails the part before any page) and after its last; if the last count
  fails, the first is compared instead, with a warning. The log gives both and which
  was used. More than 0.5% short fails the run. 0.5% is above the endpoint's drift
  (about 0.2%) and the few works that enter an in-force part during a run of days.
- **The OJ window ends yesterday.** OJ acts of the window's last day that appear while
  the pager is past their place in the URI order are missed, and 0.5% of 20,000 is more
  than a day's OJ, so the count would not catch it. The documented command and the CLI
  help end the window yesterday, and the route warns when `--to` is today or later in
  Brussels. The margin stays 0.5%.

**Page time.** A 1,000-row page of the acts part took 8 s from the start, 4 s from the
middle of the URI order and 1 s near the end; the `LIMIT 3` pages recorded for the tests
took 44 s and 38 s. The page size is not what costs: the endpoint's evaluation is. The
endpoint does not state its limit in its headers (its query form offers a client timeout
of up to 600 s); ours is the 120 s read timeout of the host policy. A page stays well
clear of it, so the page size stays 1,000.

## 4. What a stopped backfill does today

Read in `lawc.runs.service`, `lawc.runs.jobs`, `lawc.runs.fetch_state`,
`lawc.pipeline` and `lawc.fetch`, and shown at the collector level by
`test_a_restarted_backfill_starts_over_and_fetches_everything_again` on all four backfill
routes:

- A backfill is one run; it is judged and published once, after the last page.
- Stopped by a deploy, the run is `cancelled` and the job queues the same backfill again;
  killed, the job is retried once by the stalled-job recovery; failed, it is quarantined
  and never rerun automatically. **Every rerun starts from the first page.**
- **Every document is downloaded again.** eu_cellar's requests are never conditional
  (one URL serves four languages), so `fetch_state` is not consulted at all.
- **Staged items of the stopped run are not reused**; nothing reads them but the
  retention job. (A run that finished collecting and whose publish died is republished
  from its staged rows: that is the one reuse.)
- The bytes are stored once (content-addressed blob, `raw_snapshot` upsert), and at
  publish an already published document is `unchanged`.

So a backfill does not resume. With one route per part, a restart costs one part's time
(at most the acts part's 4.2 days; the OJ part can be cut into quarters). Resuming is
filed as a follow-up. One way to do it: when a backfill starts, take the staged
documents of the source's latest unpublished backfill with the same window and route,
skip the fetch for a reference that matches, and parse its bytes from the blob store
again, so the new run still stages and judges what it parsed itself.

## 5. The healer's fallback

`jobs.next_route` took the next route in `routes()` order, so after a failed `sparql`
run the triage would have tried a backfill-only route, failed at once and found no route
left. It now takes the next route that can discover; `sparql`, which discovers and
backfills, stays a fallback after `feed`, and nothing follows `sparql` for eu_cellar.
`docs/collectors.md` §3 and §7 say so.

## 6. Left out

- Resuming a stopped backfill (above): a follow-up.
- Refusing a multi-day window for the in-force routes (section 3): a warning instead.
- Removing the 3,956-work overlap (section 2): kept, documented.

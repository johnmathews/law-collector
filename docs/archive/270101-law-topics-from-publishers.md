# Law topics from the publishers' values

**Status:** superseded by [Law topics](../specs/270102-law-topics.md) (2027-01-02). The list here has 26 topics and the publishers' values fill it. The values failed their test, so nothing of this design is used. Its counts of what publishers give are still the only ones.

> Purpose
>
> **Proposal:** one list of [26 topics](#3-the-list), filled from what publishers already give. No model.
> **Share without a model:** all 22,399 Dutch laws in force, all 156 gazette texts in the sample, and 98% or more of
> EU acts. In the UK: 98% of GOV.UK guidance, and few Acts of Parliament (6 of 30 in a sample).
> **Tested:** the publishers' values [do not pass](#81-the-result), and a model does.
> **Decided:** [the owner's answers](#10-what-the-owner-decided).

## 1. The design in short

- Each publisher's own values are kept unchanged and mapped to the list by a table in the code.
- A document can have several topics. Dutch laws have 1.2 on average.
- A few rules fill gaps. Each topic says whether the publisher or a rule gave it.
- A document without a topic says "no topic", and a filter reports how many of those it left out.

## 2. What publishers give today

| Source | Field and vocabulary | Values | Counted | With a topic |
| --- | --- | --- | --- | --- |
| Dutch laws (`nl_bwb`) | `overheidbwb:rechtsgebied`, the publisher's fields of law | 101, of which 31 main | all in force: 22,399. All version records: 150,393 | 100% of both |
| EU acts in force (`eu_cellar`) | directory code | 434 in 20 chapters | 44,421 | 99.9% |
| | EuroVoc | 5,280 | the same | 85.3% |
| | subject matter | 336 | the same | 99.9% |
| EU consolidated texts in force | directory code of the base act | | 15,241 | 99.9% |
| Official Journal since 2024-12-16 | directory code | | 20,234 | 58%, and 98% with the rules of section 5 |
| | EuroVoc | | the same | about 100% |

The Dutch gazettes (`nl_op`) use `OVERHEID.category`, a list of 17 themes with 112 narrower values. "Recent" means changed
since 2024-09-17, the period that Constanto collects.

| Gazette | Recent publications | With a theme | Whole collection |
| --- | --- | --- | --- |
| Staatsblad | 1,169 | 99.3% | 40.5% of 49,897 |
| Staatscourant | 145,952 | 100% (one without) | 99.9% of 868,409 |
| Tractatenblad | 311 | 100% | at least 50.7% of 16,031 |
| Kamerstukken | 60,926 | 53.1% | 72.7% of 472,956 |
| Handelingen | 5,817 | 99.0% | 99.6% of 63,003 |
| Questions with answers | 7,199 | 99.8% | 99.1% of 92,640 |
| Questions without answers | 5,358 | 99.9% | 98.8% of 68,531 |

Constanto collects no papers that exist only as a PDF, and those are the ones without a theme. In a sample of 265
records, all 156 with a text had a theme, and all 71 without a theme were PDF-only Kamerstukken.

| UK portal | Field | Counted | With a topic |
| --- | --- | --- | --- |
| GOV.UK | `taxons`, 20 topics at the first level | statutory guidance: 1,324 | 98.9% |
| | | regulation: 813 | 98.4% |
| | | competition cases: 2,603 | 100% |
| | | consultations: 7,599 | 97.5% |
| | | tax manuals: 255, and their 86,207 sections | 29%, and one section |
| legislation.gov.uk | `dc:subject`, free headings | 79 instruments in the publisher's sample files | 76 |
| | | 30 Acts in the same files | 6 |
| | | 7 retained EU acts in the same files | 0 |
| FCA Handbook | unknown | not counted: it needs an account | unknown |

The publisher picked those sample files, so they give no share for its 300,000 documents.

## 3. The list

A document counts under each of its topics. "Dutch laws" and "EU acts" are those in force. "Gazettes" are the recent
publications without the Tractatenblad.

| Topic | English | Dutch | Dutch laws | Gazettes | EU acts |
| --- | --- | --- | --- | --- | --- |
| `government` | Constitution and government | Staat en bestuur | 2,715 | 15,394 | 2,095 |
| `foreign` | Foreign affairs and sanctions | Buitenlandse zaken en sancties | 1,271 | 6,974 | 8,034 |
| `migration` | Migration and nationality | Migratie en nationaliteit | 643 | 3,125 | 633 |
| `security` | Public safety and defence | Veiligheid en defensie | 1,649 | 5,038 | 121 |
| `criminal` | Criminal law | Strafrecht | 827 | 1,932 | 458 |
| `courts` | Courts and procedure | Rechtspraak en procesrecht | 754 | 1,413 | 0 |
| `civil` | Civil and family law | Burgerlijk recht en familierecht | 678 | 108,600 | 137 |
| `business` | Business and company law | Ondernemingen en ondernemingsrecht | 1,079 | 3,092 | 675 |
| `competition` | Competition, state aid and procurement | Mededinging, staatssteun en aanbesteding | 132 | 1,178 | 8,713 |
| `finance` | Banking, insurance and markets | Banken, verzekeraars en financiële markten | 562 | 260 | 968 |
| `tax` | Tax | Belastingen | 1,348 | 1,956 | 487 |
| `customs` | Customs and trade | Douane en handel | 298 | 1,278 | 3,647 |
| `economy` | Economic policy and public finance | Economisch beleid en overheidsfinanciën | 1,119 | 14,429 | 2,488 |
| `employment` | Employment | Arbeid | 1,532 | 2,567 | 883 |
| `social` | Social security and pensions | Sociale zekerheid en pensioenen | 1,393 | 2,544 | 273 |
| `health` | Health and medicines | Gezondheid en geneesmiddelen | 1,634 | 7,929 | 487 |
| `food` | Agriculture, fisheries and food | Landbouw, visserij en voedsel | 888 | 3,564 | 11,965 |
| `products` | Consumers and product rules | Consumenten en producteisen | 116 | 0 | 5,322 |
| `environment` | Environment, nature and water | Milieu, natuur en water | 1,159 | 5,449 | 1,814 |
| `energy` | Energy | Energie | 0 | 2,139 | 667 |
| `housing` | Planning, building and housing | Ruimtelijke ordening, bouwen en wonen | 726 | 19,499 | 0 |
| `transport` | Transport | Verkeer en vervoer | 1,977 | 3,249 | 1,658 |
| `digital` | Data, telecoms and digital services | Data, telecom en digitale diensten | 357 | 1,523 | 766 |
| `ip` | Intellectual property | Intellectuele eigendom | 157 | 0 | 104 |
| `education` | Education and science | Onderwijs en wetenschap | 1,158 | 3,356 | 450 |
| `culture` | Culture, media and sport | Cultuur, media en sport | 2,625 | 2,085 | 96 |

- **Civil, gazettes:** mostly court notices about people and firms (36 of 36 in the sample). A rule moves them to `courts`.
- **Competition, EU:** 6,615 of them are merger decisions.
- **Energy, Dutch laws:** the publisher has no such field. A rule finds 171 laws (section 5).

**Why none of the existing lists**

| Candidate | Size | What is wrong for a customer |
| --- | --- | --- |
| EuroVoc, top level | 21 | one topic "Law", tax inside finance, and geography as a topic |
| EU directory, chapters | 20 | only what the EU may regulate: no housing or civil courts, and criminal law is hidden |
| Dutch fields of law, main values | 31 | no energy, and private law split as lawyers do it |
| Gazette themes | 17 | tax and banking sit inside finance, and criminal law inside "Recht" |
| Own list | 26 | each publisher's values need a mapping, which has to be kept up |

## 4. How each publisher's values map

The most specific value wins: "pensioenrecht" gives `social`, although its main value also covers employment.

| Topic | Dutch fields of law | Gazette themes | EU directory codes | GOV.UK topics |
| --- | --- | --- | --- | --- |
| `government` | staats- en bestuursrecht | Bestuur, Staatsrecht, Bestuursrecht | 01, 2020 | Government, Regional and local government |
| `foreign` | internationaal publiekrecht | Internationaal | 11, 18 | International, Going and being abroad |
| `migration` | migratierecht | Migratie en integratie | 1910, 20 | Entering and staying in the UK |
| `security` | openbare orde, militair recht | Openbare orde en veiligheid, Defensie | 19 | Defence |
| `criminal` | strafrecht | Strafrecht, Criminaliteit | 1930 | Crime, justice and law * |
| `courts` | procesrecht, tuchtrecht | Recht (other values) | none | Crime, justice and law * |
| `civil` | personen- en familierecht, contracten, goederenrecht, internationaal privaatrecht | Burgerlijk recht | 1920 | Parenting and childcare |
| `business` | ondernemingspraktijk, insolventierecht | Economie (other values) | 06, 13, 17 | Business and industry * |
| `competition` | mededingingsrecht | Markttoezicht | 08, 0630 | Business and industry * |
| `finance` | bank- en effectenrecht, verzekeringsrecht | Financieel toezicht | 0620 (banks, insurers, exchanges), 1040 | Money * |
| `tax` | belastingrecht | Belasting, Internationaal: fiscaal | 09 | Money * |
| `customs` | invoer en douane | Handel | 02, 1160 | Business and industry * |
| `economy` | financieel en economisch recht | Financiën, Economie: beleid | 0107, 0160, 10, 14 | none |
| `employment` | arbeidsrecht, ambtenarenrecht | Werk | 05, 05200510, 05200520 | Work |
| `social` | sociaal zekerheidsrecht, pensioenrecht | Sociale zekerheid | 052005, 052040 | Welfare |
| `health` | gezondheidsrecht | Zorg en gezondheid | 1530, 133015, 062050 | Health and social care |
| `food` | agrarisch recht, levensmiddelenrecht | Landbouw, Voeding | 03, 04, 1540, 133014, 152020 | Environment * |
| `products` | consumentenrecht | none | 1330, 1520 | Business and industry * |
| `environment` | milieurecht, waterrecht | Natuur en milieu, Waterbeheer | 15 | Environment |
| `energy` | none | Energie | 12 | Environment * |
| `housing` | omgevingsrecht, bouwrecht | Huisvesting, Ruimte, Bouwnijverheid | none | Housing, local and community |
| `transport` | vervoersrecht, verkeersrecht | Verkeer, Transport | 07, 1360 | Transport |
| `digital` | informatierecht, privacy | ICT | 132060, 1620 | none |
| `ip` | intellectuele eigendom | none | 1720 | Business and industry * |
| `education` | onderwijsrecht | Onderwijs en wetenschap | 16, 131030 | Education, training and skills |
| `culture` | cultureel recht, sportrecht | Cultuur en recreatie | 1640 | Society and culture |

\* One GOV.UK topic covers several here, so its second level decides. That level is not mapped yet.

**What does not map**

- **No value at the publisher:** energy in Dutch laws, and products in the gazettes. Intellectual property is only in the
  list for treaties.
- **Too vague:** GOV.UK's "Corporate information" and "Life circumstances". They give no topic.
- **"Arbitrage"** only marks treaties with such a clause. It counts as `courts` for the 32 Dutch laws with nothing else.
- **Regional policy** (EU chapter 14) fits `economy` only loosely.
- **Treaties** in the Tractatenblad also use a list of their own, with 58 values. Some Staatscourant items use the general
  government list, with 93. Both are mapped in `src/lawc/topics/nl_op.py`.
- **Provisional data:** the EU marker `OP_DATPRO` stands for an act that is not filed yet, and gives no topic.

## 5. What fills the gaps

| Rule | Measured on | Gives a topic | Right | Use it |
| --- | --- | --- | --- | --- |
| A corrigendum takes the topics of its act | all 2,390 EU corrigenda without a code | 2,353 | same law | yes |
| A court notice is `courts` | 5,258 EU notices, and 36 Staatscourant items sampled | all | all 36, by title | yes |
| An EU exchange rate is `economy` | 517 | all | by type | yes |
| Energy words in the title of a Dutch law | 171 laws, 50 titles read | 171 | 49 of 50 | yes |
| A tax manual and its sections are `tax` | 86,462 on GOV.UK | all | by publisher | yes, with the UK |
| The FCA Handbook is `finance` | not counted | all | by publisher | yes, with the UK |
| Topics of the laws named as legal basis | 155 local Dutch laws | 141 | 85% of topics | no |
| The ministry | 157 Dutch laws | 113 | 41% of topics | no |

The last two were tested against the publisher's own topics, and fail the mark of section 8.

**No model, as designed before the test** ([the result](#81-the-result)). Only UK Acts would need one, and how many there are is not counted. It would read the title and the
opening text, and could answer only with topics from the list. List prices, with an assumed 3,000 tokens in and 300 out:

| Model | One document | Today's 181,548 works | All 300,000 UK documents |
| --- | --- | --- | --- |
| Claude Haiku 5.5 | $0.00045 | $82 | $135 |
| Claude Sonnet 5.6 | $0.009 | $1,634 | $2,700 |
| Claude Opus 5.6 | $0.018 | $3,268 | $5,400 |

Batches cost half. The cheapest model that passes the test of section 8 would be chosen.

## 6. What a reader sees

All names are proposals. Every work in the API gets `topics`:

```json
"topics": [
  {"topic": "environment", "origin": "publisher", "value": "Milieurecht"},
  {"topic": "energy", "origin": "rule", "value": "title: Energiewet"}
]
```

- `origin` is `publisher` or `rule`. `model` is added only if a model ever is.
- An empty list means that no topic is known. The web app shows "No topic".
- `GET /v1/topics` lists the topics in both languages, and the sources that have no value for each.
- The Dutch word is "rechtsgebied", as in the brand's word list.

| Place | What the filter does |
| --- | --- |
| Works, search, changes | `topic=tax&topic=customs` finds either, combined with the other filters as today. An unknown topic gets a `422` that lists the known ones |
| The same | `topic=none` finds what has no topic |
| Each filtered answer | `topic_gaps` says how many matching documents have no topic, and which sources have no value for this one. T6 first times this count on 181,548 works. If it is slow, the answer has it only on request |
| Changes | uses the law's topics of today, as the other filters do |
| Watches | `topics` in the watch, tested when a change is sent |

**When a law's topics change later:** a law that joins a topic reaches the watch from its next change on. A law that
leaves stops reaching it. The law itself did not change, so the change feed gets no event. The watch gets a short
message of its own, `topics.changed` (section 10).

## 7. Storing and keeping current

- **`parse` stays pure.** It copies the publisher's values from what discovery passes along. The pipeline maps them afterwards.
- **Stored:** the publisher's values on the work, and a table `work_topic` with topic, origin, value, since and until.
- **A new mapping** runs over the stored values with `lawc topics remap`. It needs no request to a publisher.
- **A new value at the publisher** is stored, counted and reported to the owner until it is mapped.
- **An incomplete answer** never removes a topic, as for the other EU fields today.
- **A topic is not a change of the law.** Storing one writes no change event, moves no `retrieved_at` and no hash, and
  does not count in a run's share of changed works, which can hold a run.
- **Refused EU documents** are remembered by a digest of their description (`made_from`, `src/lawc/runs/failures.py`).
  The two new fields stay out of it, with a test. Otherwise about 350 documents are downloaded and refused again.

| Source | Where old documents get their topics | Requests |
| --- | --- | --- |
| `nl_op`, 87,739 works | the metadata record already in the database | 0 |
| `nl_bwb`, 47,177 works | the daily SRU list, whose field the collector drops today | about 151 |
| `eu_cellar`, 46,632 works | two more fields in the metadata query, 40 works at a time | about 1,170 |

The sweeps run in a slot that the coordinator gives: not from 06:15 to 08:00 Amsterdam time, and not beside a
correction. On any block they stop, without a retry, and the owner is told.

When SRU is down, `nl_bwb` falls back to a route without topics. New laws then wait for the next SRU run.

## 8. Good enough

**Test set:** 240 documents drawn at random, 80 from each source of today, and 80 more for each UK source before it goes
live. An agent labels them from the text, without seeing the publisher's values. The owner checks 20.

**Pass mark,** set on 2027-01-01, before any label exists:

- 95% of the documents have at least one right topic, in each source.
- 90% of the topics given are right, in each source and for each rule. A rule below that stays off.
- Every value in a publisher's list is mapped or marked "no topic". A test in CI checks it.

### 8.1 The result

Two readers (Claude Opus 5.6 and Claude Sonnet 5.6) each labelled all 240 documents without seeing the other's labels or the
publisher's values. They shared a topic on every document, and the main topic on 226. The table holds the
mapping against the reader that was kinder to it.

| Source | Documents with a right topic (mark 95%) | Topics that are right (mark 90%) | Without a topic |
| --- | --- | --- | --- |
| Dutch laws | 73 of 80, 91% | 76 of 95, 80% | 0 |
| Gazettes and parliamentary papers | 63 of 80, 79% | 65 of 103, 63% | 0 |
| EU | 68 of 80, 85% | 73 of 99, 74% | 0 |

**The cause is mostly the publisher's own value.** In 34 documents neither reader agrees with any topic of the mapping.
In 6 of them our table is at fault, such as short selling under `economy`. In 28 the publisher's value is about
something else. With all 6 mended, the sources reach 93%, 81% and 91%, so mending alone does not pass.

| Document | The publisher says | It is about |
| --- | --- | --- |
| Motion on breaking financial ties with UNRWA (`kst-36600-I`) | Financiën, Begroting | foreign affairs |
| Committee on fipronil in eggs (`BWBR0040109`) | Ambtenarenrecht | food |
| Inspection policy for electrical goods (`BWBR0049250`) | Levensmiddelenrecht, Bestuursrecht | product rules |
| Future of legal aid lawyers (`kst-31753-N`) | Strafrecht | courts |
| EU decision on animal health in the EEA (`22026D0960`) | external relations | food |

### 8.2 The ways on

Each model read the title and the first 3,000 characters, with one prompt that was written before the test and not changed after it.
The ranges are over the three sources and both readers. Prices are list prices for the measured tokens.

| Way | Right topic (95%) | Topics right (90%) | All 181,548 works of today | Passes |
| --- | --- | --- | --- | --- |
| Claude Sonnet 5.6, low effort | 98% to 100% | 91% to 96% | $877, or about $440 in batches | yes |
| Claude Haiku 5.5, medium effort | 96% to 99% | 79% to 90% | $61, or about $30 in batches | no |
| Mend the table | at most 81% to 93% | not measured | nothing | no |

- **Advice:** Sonnet reads every document, and the publisher's values are kept beside it unchanged.
- **Each month:** about $20, estimated from about 140 new documents a day with a text (112 in the gazettes, 27 from the EU).
- **Time:** the 240 took 136 seconds, three at a time. At that pace all works take about 29 hours. Batches were not tried.
- **UK Acts** would get a topic in the same way: about $1,450 for 300,000 documents, or half in batches. Not tested.
- **What is still open:** both readers and the model are of one family, so they can share a mistake. The owner's own check of 20
  documents is the test from outside, and comes before anything is switched on.

## 9. Building it

T1 can start at once, because it has files of its own. The rest waits until W10 of the UK run is in `main`. The
coordinator gives the migration numbers.

| Unit | What | Needs | Size |
| --- | --- | --- | --- |
| T1 | the list, the mapping of each publisher, the test set and its score | nothing | M |
| T2 | storage, the pipeline step, `lawc topics remap`, the metric for unknown values | T1, a migration | M |
| T3 | gazettes: topics from the stored records | T2 | S |
| T4 | Dutch laws: the field, the energy rule, the sweep | T2 | S |
| T5 | EU: the field, the rules, the sweep | T2 | M |
| T6 | API: `topics`, the filters, `topic_gaps`, watches, and their docs | T2, W10, a migration for watches | M |
| T7 | web app: choosing topics in search and watches | T6, a picked mockup | M |
| T8 | GOV.UK, legislation.gov.uk and FCA | T1, each source live | M |

T3, T4 and T5 can run side by side, after the coordinator's word for each. T4 and T5 change collectors that other work
changes too. Filters go live when all three pass, with every rule on. The publisher files about 108,600 gazette
items under `civil`, most of them court notices. Nearly all of those exist only as a PDF, which Constanto does not
collect; the rule for court notices keeps the others out of `civil`.

## 10. What the owner decided

On 2027-01-01:

1. **The list is these 26 topics.** Changing it later breaks customers' watches.
2. **UK Acts start with "no topic".** They are counted when legislation.gov.uk is collected, and a model is decided then.
3. **A watch says when a law joins or leaves its topic,** for changes by the publisher. A new mapping by Constanto goes in
   the release notes, because it can move thousands of laws at once.

## 11. How this was measured

All on 2027-01-01, from metadata, through the publishers' machine interfaces.

- **Dutch laws:** counts by the SRU service. Topics were read in 315 laws from seven places in the list and in the 205
  laws of the local database, whose stored files gave the legal basis.
- **Gazettes:** counts by the repository's SRU service, and 265 records read (190 Kamerstukken, 75 Staatscourant).
- **EU:** SPARQL counts over the whole of CELLAR. They move by about 0.5% between two queries.
- **GOV.UK:** counts by its search API.
- **legislation.gov.uk:** the site was in maintenance, so 116 sample files from the publisher's GitHub were read.
- **Prices:** Anthropic's list prices of 2026-12-10. The token numbers are an assumption, since no call was made.
- **Topic counts in section 3:** the mapping of section 4 applied to the publishers' values. Whether those topics are right
  is what the test set has to show.

**Requests made,** one at a time, between 15:30 and 15:57 CET:

| Host | Requests | Gap set | Errors |
| --- | --- | --- | --- |
| zoekservice.overheid.nl | 157 | 2 s | none |
| repository.overheid.nl | about 125 | 2 s | three 504s and one 414 |
| CELLAR SPARQL | 38 | 5 s | none |
| GOV.UK search API | 11 | 3 s | none |
| repository.officiele-overheidspublicaties.nl | 4 | 2 s | two 404s |
| identifier.overheid.nl | 1 | | one 404 |
| GitHub | 2 | | none |

- **No host blocked or throttled.** The gap restarted with each script, so a few requests came closer together.
- **The 504s** came from asking for records from number 20,000 on, which `docs/sources/nl-op.md` says not to do. Queries
  for a single day worked.
- A check of the two main Dutch counts afterwards took three more requests to zoekservice.overheid.nl.

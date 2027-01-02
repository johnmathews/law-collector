# Law topics: what each document is about

**Status:** approved by the owner on 2027-01-02. The questions, the storage and the job are built (T1, T2) and switched off. No customer sees topics yet. **Last updated:** 2027-01-02. **Last verified:** 2027-01-02 ([the job and the storage](../../tests/topics/test_topics_work.py), [the research](../research/law-topics.md)). **Supersedes:** [topics from the publishers' values](../archive/270101-law-topics-from-publishers.md).

> Purpose
>
> How every document gets topics from one list of 31, so that a customer can follow a field of law in any country. Read it
> before building or changing any part of topics. Why Jev does this: [ADR-0024](../adr/0024-law-topics-by-jev.md). How
> the idea works, in plain words: [the explainer](../explainers/law-topics.md).

## 1. The design in short

- Jev reads the title and the first 3,500 characters of each document, and answers how likely each topic is.
- Code keeps the topics at 0.90 or higher, at most three.
- The texts are already in the database, so topics need no request to a publisher and no change to a collector.
- A source shows its topics only after a check on that source has passed ([section 8](#8-checks-before-topics-go-live)).

## 2. The list

| Topic | English | Dutch | What belongs there |
| --- | --- | --- | --- |
| `government` | Constitution and government | Staat en bestuur | how the state, provinces, municipalities and public bodies are organised, their powers and mandates, elections, administrative law, human rights |
| `foreign` | Foreign affairs and sanctions | Buitenlandse zaken en sancties | relations with other countries, treaties, international organisations, sanctions, development aid |
| `migration` | Migration and nationality | Migratie en nationaliteit | visas, asylum, residence, border control, nationality |
| `security` | Public safety and defence | Veiligheid en defensie | police, fire service, disasters, public order, intelligence, the armed forces |
| `criminal` | Criminal law | Strafrecht | crimes, penalties, prosecution, prisons, fighting crime |
| `courts` | Courts and procedure | Rechtspraak en procesrecht | courts, judges, procedure, notices of court cases, lawyers, bailiffs, legal aid, disciplinary law |
| `civil` | Civil and family law | Burgerlijk recht en familierecht | contracts, liability, property, family, children, inheritance |
| `business` | Business and company law | Ondernemingen en ondernemingsrecht | companies, chambers of commerce, accounting, support for business and industry |
| `insolvency` | Insolvency and restructuring | Insolventie en herstructurering | bankruptcy, suspension of payments, debt restructuring, winding up of firms and banks |
| `competition` | Competition and state aid | Mededinging en staatssteun | mergers, cartels, abuse of market power, state aid |
| `procurement` | Public procurement | Aanbesteding | public tenders, concessions, the rules for buying by public bodies |
| `finance` | Banking and financial markets | Banken en financiële markten | banks, investment, securities, payment services, and their supervision |
| `insurance` | Insurance | Verzekeringen | insurers, insurance contracts and products, and their supervision; not social insurance |
| `tax` | Tax | Belastingen | taxes and levies, and the tax authority |
| `customs` | Customs and trade | Douane en handel | customs duties, tariffs, import, export, trade measures |
| `economy` | Economic policy and public finance | Economisch beleid en overheidsfinanciën | economic and monetary policy, public budgets and accounts, funds, statistics, exchange rates |
| `employment` | Employment | Arbeid | working conditions, pay, collective agreements, the employment of civil servants, safety at work |
| `social` | Social security | Sociale zekerheid | benefits, social insurance, allowances, child care, youth care and social support |
| `pensions` | Pensions | Pensioenen | old-age, survivors' and occupational pensions, pension funds |
| `health` | Health and medicines | Gezondheid en geneesmiddelen | health care and its payment, public health, medicines, medical devices, health professions |
| `food` | Agriculture, fisheries and food | Landbouw, visserij en voedsel | farming, animals, plants, manure, fisheries, food safety, protected food names |
| `products` | Consumers and product rules | Consumenten en producteisen | consumer protection, safety and technical requirements of products, chemicals, standards, gambling |
| `environment` | Environment, nature and water | Milieu, natuur en water | pollution, waste, climate, nature, water management |
| `energy` | Energy | Energie | electricity, gas, oil, heat, renewable and nuclear energy |
| `housing` | Real estate, building and planning | Vastgoed, bouwen en ruimtelijke ordening | land use plans, building and its permits, housing, rent, land registry, expropriation |
| `transport` | Transport | Verkeer en vervoer | roads, traffic, rail, shipping, aviation, vehicles |
| `privacy` | Privacy and data protection | Privacy en gegevensbescherming | personal data, data protection authorities, confidentiality of communication |
| `digital` | Telecoms and digital services | Telecom en digitale diensten | telecommunications, internet, online platforms, artificial intelligence, cybersecurity, digital government |
| `ip` | Intellectual property | Intellectuele eigendom | patents, trade marks, copyright, designs |
| `education` | Education and science | Onderwijs en wetenschap | schools, universities, training, research |
| `culture` | Culture, media and sport | Cultuur, media en sport | arts, heritage, archives, media, sport, recreation, honours |

- The list is Constanto's own. Every chapter of the EU directory and every topic of EUR-Lex's summaries has a place in it.
- The ids never change, because customers' watches name them. A new topic can be added, after a new test.
- The names, the last column and the order are part of what Jev reads, so changing a word there needs a new test too.

## 3. How a document gets its topics

**The text.** One version in one language stands for the document:

1. The version in force today. If none is in force yet, the first one to come.
2. Dutch sources: the Dutch text. A document without a default language, as in EU law: English, then Dutch, German, and any other.
3. The title, and the first 3,500 characters of the text.

**The request.** One request asks 32 questions: for each topic whether the document is really about it, and one
multiple-choice question for the topic under which a reader would look. The exact words are in
[the research](../research/law-topics.md#8-the-exact-questions).

**The rule.** For each topic, the evidence is its "yes" probability plus twice its probability in the multiple-choice
question, at most 1.

1. The multiple-choice answer comes first, unless it is "None of these".
2. Then each topic with evidence of 0.90 or more, highest first.
3. At most three in all. A document can have none.

`topics_of` in `src/lawc/topics/rule.py` is this rule, and its tests run it over the 960 saved answers. `scripts/topic_scores.py`
has a copy of its own, because it runs without the package.

## 4. When Jev is asked

- **New or changed document:** a job on a queue of its own looks every five minutes. It follows the change feed, so it sees published
  changes only, and corrections too. A run knows nothing of it and never waits for it. It asks at most 500 questions a pass,
  new documents before corrected ones.
- **The same text is paid for once.** If the title and the first 3,500 characters are those of an earlier answer, that answer counts.
- **Documents of today:** `lawc topics fill` says how many have no topics and what they would cost. With `--max-dollars N` it
  asks, and stops when all fills together have cost N. Started again, it goes on where it was. `--without FILE` leaves out a list of documents.
  A second fill is refused while one is at work. A document that gets no answer goes on the list of the job, which tries it again.
- **The daily runs come first.** The job and the fill stand still from 06:00 to 07:45 in Amsterdam, and while a run is published
  or released.
- **New cut-off:** `lawc topics apply` counts the topics again from the stored probabilities, without a request.
- **A text that changes while its question is out** keeps its old topics until the new text has an answer.

**Known limits:**

- A version that is known in advance and starts later does not ask again on the day it starts. Its opening rarely differs.
- A correction of the title alone writes no change event, so the job does not see it. The topics stay those of the old title.
- After a correction of many thousands of documents, those wait for hours, and the alert comes. New documents go first.

**What leaves the server:** the title and the first 3,500 characters of documents that are public at their publisher. Nothing about
a customer, and no id.

## 5. What is stored

| Table | Holds |
| --- | --- |
| `topic_answer` | each answer: the document, the model, the version of the questions, a hash of the text sent, its language, every probability above zero, the tokens, the time |
| `topic_lost_tokens` | what may have been paid for without an answer that can be used, so that the caps count it |
| `work_topic` | the topics of a document, with the time each one started, and ended |
| `topic_todo`, `topic_cursor` | the documents that wait, also those with topics whose source is switched off; how far the job has read the change feed, and until when it leaves a service at fault alone |

**A topic is not a change of the law.** Storing one writes no change event, moves no `retrieved_at` and no hash, and does not
count in a run's share of changed documents. A test compares all works, versions and events before and after.

## 6. What a customer sees

All names and waiting times are proposals.

| Place | What |
| --- | --- |
| Each work in the API | `"topics": ["tax", "customs"]`, the main one first. An empty list means none |
| `GET /v1/topics` | the 31 topics in English and Dutch, and the sources that have topics |
| Works, search, changes | `topic=tax&topic=customs` finds either, with the other filters. `topic=none` finds documents without one. An unknown topic gets a `422` that lists the known ones |
| Watches | `topics` in the watch |
| Web app | choosing topics in search and watches, after a mockup that the owner picks |

- **A watch on a topic and a new law:** the law's event is published before its topic is known. So watches with topics read the
  events from a cursor of their own, which waits at an event whose document has no answer yet, for at most 30 minutes.
  Other watches wait for nothing.
- **A law that joins or leaves a topic** sends the watch a short message, `topics.changed`. A change that Constanto makes for
  many laws at once, such as a new cut-off, goes in the release notes.
- **The guides say where topics come from:** read automatically from the title and the opening text.
- The public pages name no topics before they are live. Their words are the owner's choice.

## 7. Cost, limits and failures

| | |
| --- | --- |
| Documents of today | $31 for 181,548, at 4,116 tokens each and $0.042 a million |
| New documents | about $1 to $2 a month, estimated from 140 a day |
| Time for all of today's | about two hours at the tested pace of 30 a second |

- **Caps, a proposal:** $5 a month for the job and $40 for one fill, the first in
  `LAWC_TOPICS_MONTH_CAP_DOLLARS` and the second given to the command. At a cap the job stops and the owner gets an alert.
  A monthly cap of 0 stops the spending, and the alert then says so.
  Each question first sets aside the most that all its tries can cost. An answer that cannot be used and a line that broke after
  the question count as paid. When the real price is unknown, they count as one token for each character and 4,000 for the
  questions, at most 7,500 and the title. The dearest of 1,320 measured requests took 5,437. When a fill is stopped, the
  questions that are out count as the most they can cost, together about a cent and a half.
- **Switch:** topics are off until `LAWC_TOPICS_JEV_API_KEY` is set and `LAWC_TOPICS_SOURCES` names a source.
- **Key:** only the worker gets it, from the home server's vault.
- **Overloaded or over the limit (`429`, `529`):** wait as the answer says, and try again, six times with at most a minute
  between them. Then the document counts as one without an answer.
- **A document without an answer** waits an hour, then twice as long each time, up to a day. The others go on. An answer without one
  of the topics or from another model is not stored, and counts as none.
- **Five or more different documents in a row without an answer:** the service is at fault, the key is refused or the credit is gone. The
  pass ends. When nobody got an answer in it, no document is blamed, and the job asks again after 10 minutes, then after twice as long
  each time, up to two hours. An outage of a whole month counts as $3.50 at most, which is less than the cap.
- **Fewer than five on a quiet day:** each waits as a document without an answer, and the pass ends as `done`, also when the key is
  refused. The log and `topic_todo.last_error` name the reason, and the alert comes after three hours.
- **A request that the service does not take** (`400`, `413`, `422`) says nothing of the service, so the job does not count it among the
  five. The fill does: many in a row mean that the questions are wrong.
- **The alert** comes when a document has waited three hours, or when the job has not ended a pass for three hours ([health §7.6](../health.md#76-the-topics-of-documents)).
- **The text is untrusted.** Jev returns only probabilities for the 31 topics, so a text that tries to give orders can at
  worst get a wrong topic.

## 8. Checks before topics go live

The marks, for each source and against each of two readers: 95% of documents have a right topic, and 90% of the topics
given are right.

1. **The real run.** After the fill, Claude Opus 5.6 reads 360 random documents, 120 from each source, none of them from
   the tests. The topics stay hidden until a source passes.
   First, the hashes stored for the 960 tested documents are compared with the texts that were tested, so that the real run sends what
   the test sent.
2. **The UK.** Each UK source gets 120 documents of its own before topics are switched on there.
3. **A new model, list or question** repeats the test on the 960 saved documents and on 360 new ones.

## 9. Building it

| Unit | What | Needs |
| --- | --- | --- |
| T1 | **built 2027-01-02:** the list (`model.py`), the rule (`rule.py`) and the client for Jev (`jev.py`) in `src/lawc/topics/` | nothing |
| T2 | **built 2027-01-02, switched off:** the tables, the job, `lawc topics fill` and `apply`, settings, caps, metrics and the alert | T1, a migration |
| T3 | the key on the home server, the fill, and the first check of section 8 | T2, a deploy, the owner's go for the vault |
| T4 | API: `topics`, `GET /v1/topics`, the filters, and their docs | T2 |
| T5 | watches: `topics`, the cursor, `topics.changed` | T4, a migration |
| T6 | web app | T4, a picked mockup |
| T7 | UK sources, each after its own check | each source live |

The coordinating session gives the migration numbers and the order for `api/schemas`, `webhooks/` and `pipeline/`.

## 10. What the owner decided

1. **31 topics** (2027-01-01): the 26 approved before, with privacy, insolvency, procurement, insurance and pensions on their own.
2. **Jev at a cut-off of 0.90, with the checks of section 8** (2027-01-02).
3. **Nothing is translated,** and English is the language of a document that has no default.
4. **A watch says when a law joins or leaves its topic** (2027-01-01).

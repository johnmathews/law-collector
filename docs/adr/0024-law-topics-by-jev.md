# ADR-0024: Jev gives each document its topics

**Status:** Accepted. **Date:** 2027-01-02. **Deciders:** the owner.

> Purpose
>
> Records which service reads a document and says what it is about, and what would change that choice.

## 1. Context

Customers want to follow a field of law, such as tax, in every country. The publishers' own subject values do not serve
for that: for 9% to 21% of the documents in a blind test, none of the values was right. A model that reads the text does
better. Two models were compared on 360 new documents, under rules and settings fixed beforehand, with Jev at a cut-off of
0.86 ([the research](../research/law-topics.md)).

| | Mark | Claude Sonnet 5.6 | Jev 1.16 |
| --- | --- | --- | --- |
| Documents with a right topic, lowest source | 95% | 97% | 97% |
| Topics that are right, lowest source | 90% | 94% | 92% |
| Topics found | | 72% | 76% |
| All 181,548 documents | | $477 | $31 |

## 2. Decision

- **Jev, a classifier of TypeSafe AI, gives the topics,** pinned to `jev-1.16.0`.
- **The cut-off is 0.90.** Constanto's code turns Jev's probabilities into at most three topics from a list of 31. Over all
  960 labelled documents, 0.90 gives 70 wrong topics where 0.86 gives 92, and finds 76.9% instead of 77.5%.
- **Every probability is stored,** so a new cut-off needs no new request.
- **Topics go live for a source only after a check on that source passes the same marks.** No UK text was tested, so the UK
  starts without topics.

## 3. Consequences

- A second AI supplier, with a key and prepaid credit of its own.
- The title and opening text of public documents go to TypeSafe, which picks the region for each request. It says that
  it does not train on requests.
- Jev 1.16 is guaranteed until 2028-12-16, with at least 12 months' notice before it ends. A newer version needs the
  test again, because its probabilities can shift.
- If Jev stops, documents keep their topics and new ones wait. Sonnet passed the same test and can take over at about 15
  times the cost.

## 4. Alternatives

| Alternative | Why not |
| --- | --- |
| The publishers' values | failed the test in all three sources |
| Claude Sonnet 5.6 for everything | as good, at 15 times the cost |
| Claude Haiku 5.5 | 79% to 90% of its topics were right |
| Jev first, Sonnet where Jev is unsure | missed the mark on gazettes in the one test it had, and needs two suppliers |

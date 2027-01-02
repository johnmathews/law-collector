# Which model gives laws their topics: the tests

**Status:** active. **Last updated:** 2027-01-02. **Last verified:** 2027-01-02 ([the scores, counted again from the saved answers](../../tests/scripts/test_topic_scores.py)). **Supersedes:** none.

> Purpose
>
> How the choice of Jev at a cut-off of 0.90 was tested, what each test showed, and what the tests cannot show. Read it before
> trusting, repeating or changing that choice. The decision itself is [ADR-0024](../adr/0024-law-topics-by-jev.md).

## 1. The answer

- **Jev 1.16 passes every mark** on 360 new documents, under rules fixed before those documents were seen.
- **It finds as many topics as Claude Sonnet 5.6** (75.6% against 72.1%) at a fifteenth of the cost: $31 against $477 for all
  181,548 documents.
- **The cut-off of 0.90 was chosen afterwards,** on the same 960 documents that give its scores. The check of the real run
  ([design, section 8](../specs/270102-law-topics.md#8-checks-before-topics-go-live)) is its first test on new ones.

## 2. What counts as good

The marks of 95% and 90% were set on 2027-01-01, before the first label, and the limit on "found" before round 3. Each mark holds
for each source and against each reader. "Found" is counted over all sources together.

| Measure | Meaning | Mark |
| --- | --- | --- |
| Right document | the document has at least one topic that the reader gave too | 95% |
| Right topic | a topic that the model gave is one that the reader gave too | 90% |
| Found | of the topics that both readers gave, the share that the model gave | Jev at most 5 points below Sonnet |

A wrong topic sends a customer a law they did not ask for. A topic that is not found keeps a law from them. The first two
measures watch for the one, and "found" for the other.

## 3. How the tests were kept fair

Rounds 3 and 4 decided the choice. They had these rules:

1. **Rules before answers.** The marks, the settings and the way to pick a winner were written down and hashed before any test
   document was labelled or sent to a model.
2. **New documents.** The database drew 120 at random from each source: Dutch laws, Dutch gazettes, EU law. None had
   been in an earlier round.
3. **Two blind readers.** Claude Opus 5.6 read each document twice, in two separate calls without tools or memory. Each call saw
   the title and 20,000 characters, and none of the models' answers. The topics came in a different random order each time.
4. **The same for both models:** the same text, the same topics with the same explanations, the same instructions, and the same rule
   for choosing settings on older documents.
5. **"No topic" can be right,** when the reader gives none either.
6. **Each document in its own language.** EU law has no default language, so it is read in English where English exists.

**One fault was found in time.** Calls made from inside the repository carried the project's notes into every prompt. The test
stopped before the first label, and all calls ran from an empty folder with memory off.

## 4. What each test showed

| Test | Documents | Outcome |
| --- | --- | --- |
| The publishers' own values | 240 | Fail. 79% to 91% of documents and 63% to 80% of topics right |
| Round 1, 26 topics | the same 240 | Sonnet passes. Claude Haiku 5.5 fails, with 79% to 90% of topics right |
| Round 2 | 240 new | Sonnet passes. Jev alone fails on gazettes, and so does Jev with Sonnet for the unsure ones |
| Round 3, 31 topics | 360 new | Sonnet passes and wins. Jev misses "right topic" on laws (87.8%) and by a hair on gazettes (89.9%) |
| Round 4 | 360 new | **Jev passes every mark and wins** |

**Why there was a round 4.** In round 3 Jev skipped the first 500 characters and had a cut-off of 0.84. Its saved answers
showed that it would have passed from the first character with a stricter cut-off. A setting picked after seeing the answers proves
nothing, so it needed new documents.

### 4.1 Round 4 in full

Jev at a cut-off of 0.86. Each cell gives the score against reader 1 and reader 2.

| | Mark | Sonnet | Jev |
| --- | --- | --- | --- |
| Right document, Dutch laws | 95% | 100 / 100 | 99.2 / 99.2 |
| Right document, gazettes | 95% | 97.5 / 96.7 | 97.5 / 96.7 |
| Right document, EU | 95% | 98.3 / 98.3 | 99.2 / 99.2 |
| Right topic, Dutch laws | 90% | 97.1 / 96.5 | 91.9 / 91.9 |
| Right topic, gazettes | 90% | 96.3 / 97.0 | 93.7 / 95.3 |
| Right topic, EU | 90% | 94.4 / 93.8 | 95.5 / 94.9 |
| Found, of 657 topics | | 72.1% | 75.6% |

On the same documents, Jev's right topics are 2.0 points below Sonnet's (95% range: 4.5 below to 0.5 above) and it finds 3.5
points more (0.1 to 7.0 more).

## 5. Why 0.90

A higher cut-off gives fewer wrong topics and finds fewer right ones. Scores over all 960 documents that have labels for the 31 topics, 320
from each source, as the average of both readers. Brackets hold the 95% range.

"Wrong topics" is the number given that a reader did not give, averaged over both.

| Cut-off | Right topic, laws | Right topic, gazettes | Right topic, EU | Found | Wrong topics |
| --- | --- | --- | --- | --- | --- |
| 0.84 | 91.9% (89.7 to 94.1) | 92.2% (90.1 to 94.2) | 93.6% (91.5 to 95.6) | 78.3% | 108 |
| 0.86 | 92.9% (90.8 to 94.9) | 93.1% (91.0 to 95.0) | 94.9% (93.0 to 96.7) | 77.5% | 92 |
| 0.88 | 93.8% (91.7 to 95.7) | 93.3% (91.2 to 95.2) | 95.7% (94.0 to 97.5) | 77.3% | 82 |
| **0.90** | 94.7% (92.7 to 96.5) | 93.8% (91.8 to 95.6) | 96.8% (95.2 to 98.3) | 76.9% | 70 |
| 0.92 | 94.8% (92.8 to 96.7) | 94.1% (92.2 to 95.9) | 97.5% (96.0 to 98.8) | 76.1% | 64 |
| Sonnet | 95.9% (94.0 to 97.5) | 96.0% (94.1 to 97.8) | 96.1% (94.3 to 97.8) | 74.2% | 53 |

- **From 0.86 to 0.90** wrong topics fall by a quarter and "found" loses half a point.
- **The whole 95% range is above the mark of 90%** in each source at 0.90. In round 4 alone, the range for Dutch laws at 0.86 began at 88.4%.
- **Above 0.90** each further step removes fewer wrong topics and loses more right ones.

## 6. What did not help

- **More text.** With 5,000 characters in place of 3,500, Jev found 0.5 point less and Sonnet 0.8 point more. On the first 240
  documents, whole texts were no better for Jev either.
- **Skipping the first 500 characters.** Right topics fell about 1.5 points for both models.
- **Translating.** Jev was as good in Dutch as in English on the same documents.
- **Topic names without an explanation.** In rounds 3 and 4 a line on what belongs in each topic helped both models.
- **Seven other ways to question Jev.** Adding the multiple-choice probability to the "yes" probability was the one that helped.

## 7. What the tests cannot show

- **The judge is a model.** Both readers are Claude Opus 5.6, and gave the same set of topics in 326 of the 360 documents of round 4. They
  are nearly one judge. Sonnet has the same maker, so any kinship favours Sonnet. The owner accepted Opus as the judge, and no
  person checked the labels.
- **No UK document** was in any test.
- **Almost one topic in four is missed:** 23% of those that both readers gave.
- **Two kinds of document go without a topic:** items with only a procedural title, such as "Mededelingen", and minutes of a
  whole sitting of Parliament, which touch many topics.
- **Eight of the 320 EU documents** have no English text here, and were read in another language.
- **Steadiness was tested once.** Asked twice about 60 documents, Jev gave the same topics for 59 and Sonnet for 52.

## 8. The exact questions

One request for each document goes to `jev-1.16.0`. Its `state` holds the title and the first 3,500 characters. It asks 32 questions.

**For each of the 31 topics,** a question of type `noul`, which returns the probability of "yes":

```text
Is this legal document really about the topic '<English name> (<what belongs there>)'? Judge by what the document is about, not by the body that wrote it, the procedure it is part of, or what it mentions in passing.
```

**Once,** a question of type `choice`, with each English name and its explanation as the criteria, and a last option "None of
these" ("No topic in the list fits"):

```text
Under which topic would a reader look for this legal document? Judge by what the document is about, not by the body that wrote it, the procedure it is part of, or what it mentions in passing.
```

The names, explanations and their order are in [`topics.json`](law-topics/topics.json). [Section 3 of the
design](../specs/270102-law-topics.md#3-how-a-document-gets-its-topics) has the rule that turns the answers into topics.

## 9. Counting it again

[`answers.jsonl`](law-topics/answers.jsonl) holds the 960 documents of rounds 2 to 4 by their id at the publisher: both readers'
topics, Sonnet's topics, and each probability from Jev that is above zero. The documents of round 2 were labelled again in round
3, for the 31 topics, so their scores differ from those of round 2 in section 4.

```bash
python3 scripts/topic_scores.py                          # section 5
python3 scripts/topic_scores.py --round 4 --cutoff 0.86  # section 4.1
```

- The scores come out the same each time, because the answers are saved. Asking the models again gives slightly different answers.
- The 95% ranges come from random redraws of the documents, 10,000 for round 4 and 2,000 for section 5. The script does not count them.
- Prices are list prices of 2027-01-01 for the measured tokens: $0.042 per million for Jev (4,116 tokens a document), and Sonnet at the
  batch price.

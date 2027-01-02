# Jev gives laws their topics, at a cut-off of 0.90

The owner chose Jev for the law topics, with a cut-off of 0.90 and three checks
([ADR-0024](../docs/adr/0024-law-topics-by-jev.md), [the tests](../docs/research/law-topics.md)). Nothing is built yet.

## 1. How it got there

- **Two more rounds on 1 January,** 360 new documents each, with the rules written down and hashed first. Sonnet won the first and
  Jev the second.
- **The owner's doubts made the test better.** Skipping the first 500 characters was the owner's idea to try, and it did not
  help. The question whether 0.88 would be better than 0.86 led to the table that shows 0.90.
- **No person checked the labels.** The owner was to judge 20 documents and decided that Claude Opus is good enough.

## 2. What we learned

- **A setting seen afterwards proves nothing.** After round 3 a stricter cut-off would have let Jev pass. Only new documents could
  show that it was no accident.
- **A model that gives probabilities is worth more than its score.** The cut-off can move later without asking again.
- **Calls from inside the repository carried the project's notes** into each prompt. It showed in the token count, before any label
  was made.
- **The old plan fell away.** Topics from the texts need no new fields from publishers, no sweeps and no change to a collector.

## 3. What is next

The design's units T1 to T7 ([section 9](../docs/specs/270102-law-topics.md#9-building-it)). Topics stay hidden until a check of the
real run has passed, and off for the UK until its own documents have.

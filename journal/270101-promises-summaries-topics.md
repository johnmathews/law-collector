# What customers can count on, summaries and topics

The owner asked for a public page that says what customers get and can count on, and nothing on how we collect. They also
asked for summaries of changes and for law topics (issue #157).

## 1. What the owner decided

- **The page `/how-it-works`:** layout A with four tiles added ("no need to be concise on a landing page"). "Links to the
  original" comes off the page. The English words are still being read.
- **Summaries:** build them with Claude Sonnet 5.6, at most $12 a day and $40 a month, in English only at first, and
  switched on only after a test on 200 changes ([design](../docs/specs/270101-change-summaries.md)).
- **Topics:** one list of 26 for every country, filled from the publishers' own values and a few rules, with no model
  ([design](../docs/archive/270101-law-topics-from-publishers.md)). UK Acts start with "no topic".

## 2. What we learned

- Two promises on the page of today say more than the code does. A correction changes a text in place, so "Nothing we
  publish is overwritten" goes. A held day goes out later, so changes are sent "on the day we publish them".
- The cheap model made false statements with real numbers from the wrong paragraph, and a check on numbers alone found none
  of them.
- Asked for English, Sonnet once answered in Dutch. The language of an answer needs a check in code.
- All 22,399 Dutch laws in force have a field of law at the publisher, in records we read every day and do not store.

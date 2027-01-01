# Each change says what kind it is (S2, issue #95)

Every new event about a provision now has a `change_class`, so a client can tell a new amount from a new quotation mark.
Nothing is hidden: the feed and webhooks carry every class. The rules are in
[pipeline section 6.1](../docs/pipeline.md#61-the-class-of-a-change).

## 1. What we decided

- **A short list of harmless differences, and `text` for the rest.** The first sketch compared the texts with all marks
  removed, so "1.5" and "15" were the same to it. The new rules compare word by word and then look at each gap.
- **No `spelling` class.** No safe rule exists without a dictionary, and we add no dependency for it.
- **A capital is `text`.** "De Wet" is often a defined term, and "de wet" is any law.
- **A comma inside a sentence is `text`,** also in the example of issue #95 ("tweede lid wordt" to "tweede lid, wordt").
- **A small change with a new number is `text`.** "Only the formatting" would hide the new number.
- **No migration:** the class is in the event's `details`. Older events give null.

## 2. What the review found

A second reader tried to get a change of the law into a small class, and did so with made-up pairs:

- A limit beside a reference was called `reference`. A list of units would never end, and a pattern for lists of articles
  kept growing exceptions. Now only a number directly after the word that refers counts, and every other one is `figures`.
- A pair that differed only in a space was called `reference`, because the comparison dropped spaces.
- "Deleted by Regulation 5/2020, except for paragraph 2" was `repealed`. Now nothing may follow the act.
- A middle dot, a minus and a prime looked like a bullet, a dash and a quotation mark.
- An error in the rules would have stopped a run. Now the event goes out without a class.

Each kind of pair is in the tests. Of the 1,396 real changes, six got another class, and all six became `text`.
One of them is a loss: „klein gevaarlijk afval” with other quotation marks is now `text`, because a single mark can be a
prime.

## 3. What we measured

On 1,396 real Dutch changes, 48 are in a class that will get no summary (`moved` and `punctuation`), and 3 are
corrections. All 48 were read, and none is a change of the law. 15 of the 16 in `punctuation` are one edit: "(melding
lozing" became "(melding: lozing" in the headings of one law.

The sketch had 57 in those three classes. The nine that left are two commas inside a sentence, four
capitals, two words that were joined or split, and the quotation marks above.

## 4. What is not checked

- German and French have no real pairs in the repository, so their cases are made up. English has one, the GDPR.
- UK law is not collected yet. Its words for a repealed provision need a look when it is.

# Checks that a new source cannot skip

An unknown mark for deleted text in the EU files was skipped without a word, and 47,052 published texts needed a
correction. W7 makes that impossible for a new source ([collectors §5.1](../docs/collectors.md#51-the-marks-and-a-second-reading)).

## Decisions

- **One object, `FileChecks`, on the collector's class.** It asks for results: a count of the marks, and a second
  reading. It does not ask how, because Finland and Sweden tell the old text from the coming one only by words.
- **The gate stands in front of the reader,** in a run, in replay and in the repair agent's replay. The document fails alone as
  `unknown_mark`, a stage like `parse`. So the failures, the alert, the daily email and `lawc reparse` needed no
  change, and neither did Grafana.
- **The suite chooses the breaks,** not the source. A source that picks its own places can pick easy ones.
- **Each known mark also gets an invented name in the file.** `unknown_mark` shows one kind of mark only, and a count
  can find unknown elements and still know attributes by name.
- **Sharing code is found by watching which functions run,** in the reader and in the checks. An
  import says less: a check may import what it does not use.
- **Also a source that is not enabled must have it,** since a run by hand publishes.
- **The name and the zone of a country come from its source,** so a new country changes no shared code. The time
  zone database says which zone belongs to which code, and `UK` has none.

## Found on the way

- A mended list did not bring a refused document back in a look-back: the refusal held while the portal described it
  the same way. The digest of an `unknown_mark` now contains the list.
- After `overlap_hours`, a daily run of a source that does not look back never lists such a document again. It takes
  `lawc run <source> --since`.
- In `eu_cellar`, every break that the suite made was noticed, in all 12 Formex fixtures. The
  first version of the suite said otherwise: it had broken the title in the ZIP's description sheet, which is no text.

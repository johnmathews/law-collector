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

- **The second reading gets a day, `on`.** Finland and Sweden print the old and the coming wording in one file. Without
  a day, a check can only accept both.

## After the review

The review made second readings that are worth nothing, and the suite called them good. The suite has these changes:

- **Each mark that is left out is put around text that we show.** Before, a reader and a second reading that both
  showed deleted text passed everything, which was the fault of the EU files again.
- **Three more breaks of our text:** other words, two words that change places, two articles that change numbers. A check
  that only counted words had passed.
- **An error is no answer.** A check that failed on each broken file had counted as one that noticed.
- **A page "under maintenance" is not an unknown mark.** Of a portal with HTML files it had become one, so the run did not
  see that the portal was down. The reader is now asked, and only its `WebPageError` counts.
- **A second reading on the class hid the tested one,** and a cache around the reader's code hid that it was shared. Both are refused.
- **A repair that changes a decision starts with a warning.** Each fixture of such a repair passes, also when the decision is wrong.
- **An enabled source with a `TODO` in `source.toml` fails.** The documents had said so, and a source with ten of them passed.

**The second review (2027-01-02) found two more:**

- **The day was the author's guess when the source states none.** `valid_from` is always filled in, so the day of
  retrieval was never used. A page with an old and a new wording kept the old one for ever, and the second reading
  agreed. Now `valid_from` counts only when `source_declared` is true, and otherwise the day of retrieval at the source, not in
  UTC. The suite also reads such a fixture as if it came long ago and far ahead: with `day_of` alone, the guess
  would still pass the suite, be published, and only then raise an alert.
- **Good sources with two nearly equal wordings were refused.** The suite broke the wording that we do not show, when the
  one we show had a link or a line break inside. Comparing the page without its tags does not see a `<br>` or a
  character by its number. So the suite puts a word more in each place and asks the reader which words it shows. That is one
  reading for each fixture, and it also replaced the special rule for titles.

`page_source` is the example for web pages: two meanings of `<sup>`, another character set, a wording
without a date, a page for people.

A mark that never holds text, such as `<br>`, and one whose text is shown on some days only are now `SHOW`: with `LEAVE_OUT` the
suite puts them around text and expects that it goes. The contract tests of `eu_cellar` take about a fifth longer.

## Found on the way

- A mended list did not bring a refused document back in a look-back: the refusal held while the portal described it
  the same way. The digest of an `unknown_mark` now contains the list.
- After `overlap_hours`, a daily run of a source that does not look back never lists such a document again. It takes
  `lawc run <source> --since`.
- In `eu_cellar`, every break that the suite made was noticed, in all 12 Formex fixtures. The
  first version of the suite said otherwise: it had broken the title in the ZIP's description sheet, which is no text.

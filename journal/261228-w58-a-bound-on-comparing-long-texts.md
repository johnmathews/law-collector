# 28 December 2026: a bound on comparing long texts (W58)

## What was wrong

The publish compares each new version of a law with the one before it. What moved *and*
changed is found by comparing texts word by word (`difflib`). The pass had a limit on the
number of pairs, none on the length of the texts. While preparing the correction of the EU
documents (W59), it stood still on 22026A02548: its annexes hold about 200,000 words, mostly
tables, and `difflib` looks at every place of every word in the other text.

## What was measured first

- **Run 47** (EU in-force texts, still collecting): all 2,734 comparisons of the versions it
  held at 03:23 CET. The slowest took 0.4 seconds. This is a tenth of the run.
- **The correction:** 9,198 documents, today's text against the text the new reader would
  give. Only the four languages of 22026A02548 were slow: 24 comparisons of 90 million to
  1,300 million steps. Every other document stayed under 6.1 million steps in all.

The time follows the number of places the two texts share, much more than their length.

## What was decided

- **Count steps, not seconds.** A time limit would give another change feed on a slower
  machine. The steps follow from the texts alone.
- **One bound over the pass, cheapest pairs first,** in place of a bound per pair and
  another in all. A short article is never left out because a long annex stands before it.
- **20 million steps:** three times what any other document needed, and 1.9 seconds for the
  slowest act.
- **Over the bound a pair is not compared:** `removed` plus `added`, with a warning in the
  log. In the trial that loses five or six moves in each language of that one act, so
  nothing cleverer is needed.

`_similarity` now walks the matching blocks itself, with `find_longest_match`, because
`ratio()` cannot be stopped halfway. A property test holds it to what `ratio()` gives, and
the 11,928 comparisons that the old code could finish gave the same result.

## For the next reader

A running backfill publishes with the image it was started with. Merging this does not reach
run 47: it has to be restarted (`--reuse-run`).

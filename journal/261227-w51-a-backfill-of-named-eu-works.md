# A backfill can name the EU works it collects

> Purpose: record why `lawc backfill` takes a list of works, and what was decided about such small runs.

## 1. Why

Run 40 published without 113 documents of 38 acts, and W50 taught the collector to read them. No command could ask for just those works. The window that holds them covers 16 days and about 19,380 works, about 86 hours of requests.

## 2. What was decided

- **One option, no new route:** `lawc backfill eu_cellar --route sparql --works ID ...`, in place of a window. The run goes through the same metadata query, fetch, parse and publish as any other.
- **At most 100 works.** It is for repairs, not a second way to backfill in bulk.
- **A work that cannot be collected fails the run before any download**, named with its reason. Leaving it out with a log line would look like success.
- **The health rules are unchanged.** A rate over 5% in 150 documents says that the reader is wrong for this shape of file, which is worth stopping for. The price is that one parse failure in a run of a few works publishes nothing. A failed fetch has a higher limit (20%), so one in eight documents still publishes the other seven.
- **No window is stored.** The re-parse reads the window to replay a run's discovery, so it refuses such a run and says to collect the works again. Publishing, dead-publish recovery, cancelling and triage do not read it.

## 3. Found on the way

The check on a CELLAR id accepted one with a line break at its end. The ids came only from the EU's own answers until now. The check is strict now.

The review found that a second `--works` replaced the first list without a word. The lists now add up.

## 4. How it was checked

The tests were written before the code. They run the recorded ZIP of W50 through the whole pipeline. Deliberate faults in each part each fail a test. No request was sent to the EU. The 38 works are collected later, after the consolidated backfill.

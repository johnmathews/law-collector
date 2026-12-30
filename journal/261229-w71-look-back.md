# 2026-12-29: the daily EU run looks back 14 days (W71)

**Why:** the EU's answers lose a work's text formats or CELEX number for a time and get them back with
the same modification date. A daily run skips the work, and after 48 hours nothing asks again. `lawc
compare` showed it: of 44 consolidated texts changed since 22 December, 10 were incomplete in run 51 and
complete a day later. Now each run reads the works of the last 14 days again and collects what is not
stored ([collectors §6.5](../docs/collectors.md#65-the-look-back),
[eu_cellar §3.1](../docs/sources/eu-cellar.md#31-the-look-back-works-that-were-incomplete-w71)).

**Choices:**

- **Fourteen days.** The longest gap seen is about 5 days.
- **"Has a row", also a withdrawn one.** Otherwise a text that was taken down would be downloaded daily.
- **Volume and failures count apart.** A busy look-back could hide a quiet feed, and four failures could
  quarantine a quiet day.
- **It ends after 1,000 documents, 90 minutes or 10 failed downloads in a row.** The day's documents wait
  for it, and one failed download can take 10 seconds of retries. Documents that failed before come last,
  so a few that always fail do not use up the limit.
- **A thousand documents** are about 250 works, too few to reach the change threshold alone.
- **A refusal holds only for the same description.** Without its Formex in the answer, an act's text is
  read from an XHTML file that may be empty or too large. Refusing the complete act for that would defeat
  the unit. So a refusal records the format that was read.
- **A document that would keep the run back is left out.** It would be found again each day and hold back
  14 days of normal documents.
- **A consolidated text whose base act gets another number is not collected again.** Its alias `cellar`
  leads to the published work.
- **A block still publishes nothing.** Publishing would mean another health rule for blocks, and the
  next run reads the same days again.
- **A file that does not exist is no outage.** A 404, 406 or 410 neither counts towards the ten failures
  in a row nor starts the count again. Otherwise a group of such files hides the good ones behind it.
- **A new schema version that only the look-back meets is seen.** The file is left out as `schema_drift`,
  before the reader can refuse it, and the run logs a warning.
- **Every failure is in the run's row, with its stage.** A run gave the reason of its first 50 only, so
  the too large 32024R1679 went unnamed in run 51 and would have been downloaded every day.

**Rejected:** a longer overlap. It would count the works of 14 days in the volume each day, and download
every one of them again.

**Not solved:** a document that a daily run refuses needs `lawc backfill --works` after the reader is
fixed, because `lawc reparse` takes backfills only. No alert tells that the look-back failed for days. The normal part
still opens a second work when a base act's number changes and the text's date moves with it.

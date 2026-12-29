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
- **At most 1,000 documents a run.** That is about 250 works, too few to reach the change threshold
  alone.
- **A block still publishes nothing.** Publishing would mean another health rule for blocks, and the
  next run reads the same days again.
- **Too large files get a list of their own in the run's row.** A run names its first 50 failures only,
  so 32024R1679 went unnamed in run 51 and would have been downloaded every day.

**Rejected:** a longer overlap. It would count the works of 14 days in the volume each day, and download
every one of them again.

**Not solved:** a document that a daily run refuses needs `lawc backfill --works` after the reader is
fixed, because `lawc reparse` takes backfills only. No alert tells that the look-back failed for days.

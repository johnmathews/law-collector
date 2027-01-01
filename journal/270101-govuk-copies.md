# Daily copies of GOV.UK

GOV.UK serves only today's text, so the copies start before there is a reader (W6). The facts, the rules and the costs are in
`docs/sources/uk-govuk.md`. The owner approved the
types and the rate of 600 requests a minute on 1 January. The source is not switched on: it waits for a first copy by hand.

## Decisions

- **The whole list each day, not a question for what changed.** The search can filter by date. But only the whole list shows
  that a type vanished, that a document is gone, or that the search stands still. It costs 78 requests.
- **The list first, then the documents.** It takes a minute or two, so little moves while it is read. It is held in memory, which
  the collector contract advises against: with 112,498 documents the process stayed at 220 MB.
- **Each reading of the list has pages of another size.** A copy keeps one answer for each address. The same pages again would
  replace the first ones, and a later reading would miss the documents that only those named.
- **Attachments come from `fetch`.** The search names them only in answers of up to 74 MB. The run handles documents one after the other, so
  `fetch` notes them and `discover` yields them next. It also runs for an answer that is taken over, so nothing is lost at a restart.
- **A 404, a 410 and a redirect are answers, and a mass of them is a gap.** The next try of the day asks them again.
- **The slow pass goes by the day of `since`, never by the clock.** A later reading of the copy has to ask the same.
- **Fixed numbers for the fewest documents of each type,** as for the FCA. A list that shrinks a little each day would pass a
  comparison with yesterday.
- **Files are counted and not copied.** The owner decides after the first copy. The run's `stats.counted` answers how many, of which type
  and how large, without a second pass over the files.
- **In shared code:** `[document_types]`, `[[leave_out]]`, `usable` for a GET, and `counted`. Each is optional.

## After the review

The review found eight ways in which a first copy could miss text and call itself complete. The rules are in §4. The choices:

- **Ask by what the copies have, not by the start of the run.** The search can stand still, or name one change late while newer ones are
  listed. An earlier start would mend the first only, and would ask a day of 86,000 documents again on each following day. So a
  document is asked when the list names it as newer than our last answer in a complete copy. That mends both, and `overlap_hours` went from
  48 to 6.
- **A list that stands still is a gap after 7 days, not after hours.** In 9,402 saved rows nothing changed on the weekend of 19 December, and
  the longest recent pause was 5 days, in November. A shorter limit would spoil most Monday copies. The run compares with its own `began`,
  so a later reading finds the same.
- **One wrong address is a warning.** As a gap it made every copy incomplete for good, and each day asked for all 119,000 again.
- **An unknown type of attachment, and a missing list of them, count as one that cannot be asked:** there can be a page. An error would
  spoil every copy if one of the 10,665 detailed guides has no list. In a sample of 30, 22 had an empty list and none lacked it. `file` and `external` are known to be none. `external`
  was not in the saved answers.
- **An answer with the text from before the change is asked again** (second review). With 6 hours of overlap in place of 48, no later day
  would have asked for it before its turn of the slow pass. The review proposed it for each answer older than the list says. It holds only for a change of the last 7 days
  before the answer: where the two disagree about a date of years ago, asking again brings nothing, and 21 such documents among 112,000
  would have spoiled every first copy. Only 48 documents could be compared, so how many there are is not known.
- **A date in the future does not say how far the list knows** (second review). One wrong date would have hidden a frozen search for years.
- **`only_paths` in the fetch layer.** The collector refuses an address that leads out of the content API. But a redirect of the portal to
  `/search/all` would still have been followed, which `robots.txt` forbids.
- **The copy's row keeps `document_types` and `knows_until`,** in `stats.copies`, without a migration. The types are in the address of the list, so
  a reading needs those of that day.

## Found on the way

- A file behind a 304 was used even when the collector would refuse it. A broken answer with an `ETag` would then have
  stayed for good. Such a file is now downloaded again.
- A first run that a person gave a late `--since` counted as complete, and the next one went on from it (#192). Before the first complete
  copy, every run now starts `initial_lookback_days` ago at the latest. This holds for the FCA's copies too.

## Open

- Welsh and other translations are not in the list. They are counted, and not copied.
- A day on which HMRC publishes all its manuals again takes almost three hours, and the FCA's copy waits for it.

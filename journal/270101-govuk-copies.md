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

## Found on the way

- A file behind a 304 was used even when the collector would refuse it. A broken answer with an `ETag` would then have
  stayed for good. Such a file is now downloaded again.
- A first run that a person gives a late `--since` still counts as complete. It is written down in §7 and not mended here: the
  rule is in shared code, and the FCA's copies use it too.

## Open

- Welsh and other translations are not in the list. They are counted, and not copied.
- A day on which HMRC publishes all its manuals again takes almost three hours, and the FCA's copy waits for it.

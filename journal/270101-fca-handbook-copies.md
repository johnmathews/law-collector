# Daily copies of the FCA Handbook

The FCA's API refuses past dates, so the copies start before there is a reader (W5). The terms, the API's facts and the
costs are in `docs/sources/uk-fca-handbook.md`. Fourteen requests are recorded, from 19:05 to 19:14 CET. One more may have gone
out: the program was stopped once while it ran, before it had written anything down.

## Decisions

- **Chapters are asked, not sections.** One answer holds all below a chapter: 2,339 requests in place of some 5,800.
- **With metadata.** It names the instruments and papers behind each rule. When a rule is replaced, that list goes with it.
- **The trees are not shortened.** `generated_at` makes the Handbook's tree a new file each day, 390 MB a year before
  packing. What is stored stays what the FCA sent.
- **A broken tree does not cost the whole day.** The run collects what the other lists name, and fails at its end. The other
  way, one bad list of standards would lose a day of the Handbook too.
- **A deleted chapter is asked all the same.** A needless request costs nothing. A chapter left out by mistake is lost.
- **An unknown id is a 400 here, not a 404.** So a chapter that the tree lists and the other route refuses keeps every
  copy incomplete. None is known, but
  revoked standards are not tried. The first copy will tell, and it is loud, not silent.
- **A copy can lack much while each request has an answer.** A review showed it: with every chapter on 404, or with one
  chapter left in the tree, the copy counted as complete, and a complete copy is not tried again. So the collector now
  names such gaps itself, against numbers written down on the first day. They are fixed numbers and not "much fewer than
  yesterday", because a list that shrinks a little each day would pass that.
- **A bad answer is asked again by the next try.** The stored one was used for the rest of the day.
- **The rate is the FCA's own limit, 60 a minute.** The owner chose it in place of our 80% rule. A 429 makes us wait
  as long as it asks, and go on 20% slower for an hour. The owner wants this for every
  portal, now and later, so it is a rule of the fetch layer. Server errors still halve the rate.

## Open

- **The time of a copy.** 39 minutes at 60 a minute if the answers are quick. Three small ones took 11 seconds each: if all
  did, it would be 7 hours, and a higher rate would not help.
- Whether `lastmodifieddate` moves with each rule, which would save most requests. It takes some days of copies.

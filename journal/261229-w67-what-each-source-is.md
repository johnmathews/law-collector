# W67: what each source is

John liked the new dashboard, and asked for two things: `12.3k` in place of 12,345, and a way to know
what a source is. `nl_bwb` says nothing to a reader who does not know the portal, and there will be
hundreds of sources. The figures are management information for John only, so they are in Grafana and
not in the API or the web app.

**Decisions.**

- `[about]` in each `source.toml` holds a full English name, the country, what it holds, a
  description, the publisher, the languages, the website and an English name per document type. It
  sits with the source, so a source cannot be added without it.
- `name` in `source.toml` stays: the API returns it.
- Two levels: an index with one line per source, and a page per source behind its name. Tried with
  300 made-up sources. One colour per source became stripes, so the bars are per country.
- "What needs a look" comes first. It is never empty: an empty table would read as good while the
  worker is down.
- "Late" looks at daily runs only. A run by hand last night must not hide that this morning's daily
  run did not come. It shows after 26 hours; the alert waits for 36.
- The last run of a day decides its square. When an earlier run of that day was published, the square
  shows both: on 27 December eu_cellar published twice, and its last run was rejected.
- Documents are counted once an hour, in a loop of its own. The count takes about 1.5 seconds on the
  live database, and grows with it.
- A run's id, kind and result travel in one number, and its place in the list is the label. That keeps
  a source at 69 new series, 1 per portal and 2 per document type.
- A killed run's row is closed later, by the source's next run or by hand. Its end and its counts are
  not its own then, so the page leaves them empty (review, round 1).
- The tiles "Time since last good run" are gone: a tile per source does not work with hundreds.

**Left out.** A map from country codes to names: the country is a field, so a new one needs no code.

**Known limit.** Grafana writes `12.3 k`, with a space.

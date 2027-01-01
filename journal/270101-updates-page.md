# 2027-01-01: an updates page that shows the growth

**Why:** the landing page listed what we cover in two lines. The owner wants it to proclaim
the breadth and depth of the collection and the pace of the beta, with confidence.

**What:** a page at `/updates` in both languages, and a fuller coverage guide:
documents per day by portal, portals over time with the United Kingdom as planned, and the
growth of metadata fields, checks, tests and updates.

**Decisions**

- It was built as a section of the landing page. On seeing it there the owner gave it a page
  of its own: the landing page stays short, keeps "What we cover", and links to it.
- The owner picked option A, "The climb", of three mockups: charts only. The bookshelf and
  the page written like a law were not chosen.
- Every number comes from one counted file, and a script counts it again from git and
  Prometheus. A figure typed into the words would be wrong within a day.
- The numbers count what the API serves. The database held 88,797 Dutch publications that
  day and served 88,001: the publisher had withdrawn the other 796, all from the
  Staatscourant. So a total can go down, and no sentence says that it only grows.
- The page carries the day of its count. It is not live: the page stays static, and a
  recount is one command and a small pull request.
- The server draws the charts. The policy allows no inline style or script, and the
  page has to read the same with scripts off.
- The EU licence's public name ended with an internal note, "EUR-Lex reuse exceptions
  unconfirmed (F11)", in every answer and in the guides. The owner had it removed. The
  question itself is still open, in `docs/sources/eu-cellar.md`, and a test now refuses such
  notes in a source's public names.

**Learned:** SVG positions in percent with text in pixels make a chart that fits any width
without a script. Only the shapes need a stretched box, with strokes that do not scale.

## The review after it was live

The page went live without a review by someone who had not written it. One ran the same
evening, on the merged code and its documents. Today's page was right (confirmed: the 18
days agreed with git), but the next recounts would not have been.

- **A recount trusted whatever `origin/main` the checkout held** (confirmed: an old one gave
  108 updates instead of 120, and the check agreed). It now fetches first, and refuses a
  shallow checkout.
- **A test held up switching a portal off**, because it wanted every portal on the page to be
  enabled. An outage must not wait for a chart, so the recount warns instead.
- **A portal being filled, or switched on and still empty, broke the page or the recount.**
  It now waits until it is switched on and holds documents.
- **One missing midnight value in Prometheus stopped every later recount.** The count now
  takes that day's last value.
- **The names beside the chart could overlap** for a small portal. They now keep their distance.
- Eight small inaccuracies in the documents, most from calling three pages "the two pages".

The pages are the same as before, byte for byte, with today's figures.

## What is deliberately not done

- How a switched-off portal looks on the page (#178), and where the axis numbers go on a phone
  (#179). Both change a look that the owner approved, so both wait for the owner's pick.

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

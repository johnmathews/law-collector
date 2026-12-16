# W27: eu_cellar parsing fixes before its backfill

> Purpose: record what run 2 of eu_cellar on the home server found, the changes made
> before the backfill (older Formex schemas, the ZIP bounds, halving a metadata batch at
> the row cap), the numbers chosen and why, and what is left.

## 1. What happened

Run 2 on the home server (2026-12-16) found 992 documents, parsed 976 and failed 16. It
was quarantined for schema drift: `formex-02` (4 files) and `formex-03` (4 files) were not
in `source.toml`. The 16 failures were:

- 8 × `the file declares schema 'formex-03'|'formex-02', which source.toml does not
  list`: Regulation (EC) No 1950/2006 (CELLAR `1d023294-…`, formex-03) and Directive
  2005/28/EC (`d8a4e22f-…`, formex-02), each in nl, en, de and fr.
- 8 × `the Formex ZIP holds 389 files, more than 300`: the consolidations of Regulation
  (EU) No 36/2012 and Decision 2013/255/CFSP, four languages each, 1.3 MB ZIPs.

The raw snapshots (sha256-checked) were copied off the server for this unit.

## 2. formex-02 and formex-03

Both families now sit in `source.toml`. The parser needed no change. Field by field,
against what a formex-05/06 act gives:

- title (`TITLE`), language (`LG.DOC`), recitals (`CONSID`, numbered from `NO.P`),
  articles (`ARTICLE IDENTIFIER`, label `TI.ART`), chapter and section titles
  (`DIVISION`, to `txt`), the final formula and signatures (`FINAL`), footnotes (`NOTE`),
  quotation marks (`QUOT.START`/`QUOT.END`), tables, and the annex file the descriptor
  lists (`DOC.SUB.PUB`) all use the same elements and come out the same way.
- The elements not in the formex-05/06 fixtures are `ANNEX` (an annex file's root;
  formex-05/06 annex files use it too, there was just no fixture with one), `BLK`,
  `TI.BLK` and `GR.SEQ`. They render as lines like any block, which is right: `TI.BLK`
  titles a group of table rows.
- Neither act has article subtitles (no `STI.ART` in the files), so their articles have
  no heading. That is the source, not a loss.
- Dates come from the SPARQL metadata, not the Formex file, so nothing changes there.

Each family has one golden fixture, English: `formex02_directive_en` (11 KB ZIP) and
`formex03_regulation_en` (14 KB ZIP). No SPARQL answer was recorded with the raw files,
and no live request was allowed, so their hints carry only what the files state (CELEX
from `NO.DOC` and `LEGAL.VALUE`, the document date, the OJ L issue and its date, class
`resource_legal`) and the four Formex languages the run fetched. Titles in 24 languages
and the ELI are absent. The reference's `note` says this, and so does the doc (§6).

`formex-01` and `formex-04` were not seen. They are not declared: a file declaring one
stays schema drift until a sample has been read. The backfill may meet them (acts of
about 2004 and 2006 to 2007, by the numbering); if it does, the same check applies.

## 3. The ZIP bounds

The 300-file bound counted members. Those two consolidations have 389: their XML, the
descriptor and 387 TIFF images (696 inline character images and 78 figures referenced by
`INCL.ELEMENT`). Counting members does not measure the risk anyway: a zip bomb is one
member that expands a thousandfold. The bounds now are:

| Bound | Value | Largest seen | Why this value |
| --- | --- | --- | --- |
| members | 2,000 | 389 | five times the largest; the coordinator's floor |
| one member, unpacked | 64 MiB | 0.9 MB | room for an act of about 10,000 pages at that act's 6 KB a page |
| all members, unpacked | 256 MiB (unchanged) | 2.4 MB | a hundred times the largest |
| expansion of a member over 1 MiB | 100 times | XML 6.6, TIFF 4 | a bomb is about 1,000; a small member is harmless whatever its ratio |

The sizes the ZIP declares are checked before any member is read, as a cheap first
filter. The first attempt also said a lying header could not get past them, because
`zipfile` truncates a member to its declared size. That was wrong, and the gate caught it
(round 1). In CPython 3.13, `ZipExtFile.read()` with no size calls `_read1(MAX_N)`, and
`MAX_N` is `1 << 31 - 1`, which is 1 GiB. It inflates up to that much and only then cuts
to the declared size and fails the CRC. A member declaring 1,000 bytes that held 1 MB
of deflated zeros would allocate about 1 GiB, the worker's whole limit, before the
`ParseError`: an OOM kill instead.

So `FormexZip` (attempt 2):

- accepts only stored (0) and deflated (8) members, the methods CELLAR uses. Any other
  method, such as bzip2 or LZMA, is a `ParseError` naming the member. Its decoder's memory
  was not what the bounds were set for.
- reads each member through `archive.open(info)` in 64 KiB chunks. `read(n)` passes `n`
  to `decompress(data, max_length)`, so each step inflates at most a chunk. The bytes are
  counted per member against `min(declared size, MAX_MEMBER_SIZE)` and across the
  members read against `MAX_UNCOMPRESSED`; over either is a `ParseError`. `zipfile`
  itself ends a deflated member at its declared size and then fails the CRC, so in
  CPython the per-member count is a second guard, tested by lowering the bound after the
  header checks.
- is also what `declared_schema_version` reads through.

Measured with tracemalloc, a main file that declares 1,000 bytes and inflates to 32 MiB
(a 33 KB ZIP): read whole, the peak was 81,191,197 bytes. Read in chunks it is 252,272
bytes, then a `ParseError` (`Bad CRC-32 for file 'X.xml'`). The test bounds the peak at
4 MiB and takes 0.09 s.

Reading a member could also raise `BadZipFile`, `zlib.error`, `EOFError`,
`NotImplementedError` or `RuntimeError` straight out of `parse` and out of
`declared_schema_version`. Those are now a `ParseError` naming the member.

The 389-member ZIPs (1.3 MB each) are not committed: a fixture stays under about 1 MB in
this public repository. `test_a_consolidation_with_389_files_parses` builds an archive of
that shape (2 XML files, 387 TIFF members). The one-off check in §5 parsed the real ones.

## 4. Metadata batch at the 10,000-row cap

`_metadata` asked for a batch of 40 works with `LIMIT 10000` and failed the run when the
answer reached it. Now an answer at the cap is never used: the batch is asked for again
in two halves, depth first, and so on down to one work. Each halving is a warning in the
log and an increment of `lawc_collector_metadata_batch_halvings_total{source}`. That
counter is defined in the eu_cellar package, because the shared
`lawc.collectors.metrics` module is outside this unit's footprint; it can move there if a
second source needs it. There is no alert. One work whose metadata alone reaches the cap
is a `CollectorError` naming it.

The tests' fake endpoint now cuts the metadata answer at the query's `LIMIT`, as CELLAR
does. With the cap lowered to 200 (the recorded batch has 418 rows), discovery gives
the same references with the same hints as an uncapped run. With the cap at 50, it fails
naming `7218f8a8-…` (53 rows).

## 5. Verification

Red first, before any source change:

- `lawc replay eu_cellar`: `8/10 fixtures match`; both new cases failed on `the file
  declares schema 'formex-02'` and `'formex-03'`, `which source.toml does not list`.
- Parse tests: 9 failed. The schema pin failed on `'formex-05' != 'formex-02'`. The two
  fixtures raised `ParseError: the file declares schema …`. The 389-member test raised
  `ParseError: the Formex ZIP holds 389 files, more than 300`. The member-count test
  failed on `AttributeError: … no attribute 'MAX_MEMBERS'`, the member-size test on
  `… no attribute 'MAX_MEMBER_SIZE'`. The total test failed on `Regex pattern did not
  match … 'the Formex ZIP unpacks to more than 6698 bytes'`. The ratio test failed on
  `DID NOT RAISE ParseError`. The corrupt-member test raised
  `zipfile.BadZipFile: Bad CRC-32 for file 'X.xml'`.
- Discovery tests: 2 failed. Both hit the old refusal: `CollectorError: the SPARQL
  metadata of 10 works (… to …) reached the cap of 200 rows and may be cut short;
  refusing to use it`, and the same at 50 rows.
- Attempt 2, the streamed reader: 3 failed. The lying-size test failed on `AssertionError:
  peak 81191197 bytes` (a `ParseError` came, but only after inflating everything). The
  method test failed on `DID NOT RAISE ParseError` (a bzip2 member passed). The
  running-count test failed on `AttributeError: … no attribute 'FormexZip'`.

After the change, `lawc replay eu_cellar` gives 10/10. The existing expected files did
not change. All 16 raw snapshots of run 2 parse with the shipped parser and
`source.toml`, in each of the four languages: 1950/2006 gives 19 provisions (formex-03),
2005/28/EC 46 (formex-02), the consolidation of 2013/255/CFSP 43 and that of 36/2012 79
(both formex-06). `declared_schema` reads formex-02 ×4, formex-03 ×4 and formex-06 ×8.

## 6. Docs

`docs/sources/eu-cellar.md` covers the new families (§1, §5), the ZIP bounds (§5), images
as a known limit (§5), the halving and its counter (§3), the two fixtures and why the
389-member ones are not committed (§6), and the replay and 16-file check (§8). §7 had
the mass re-ingestion at about ten hours, from the request rate alone. Run 2 measured
about 2.3 s a document, so 37,000 references take about 24 hours.

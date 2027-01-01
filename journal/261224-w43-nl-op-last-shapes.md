# W43: nl_op reads the last unread shapes of windows 2 to 4

> Purpose: record how nl_op came to name or read the four files that kept backfill runs 21, 22 and 25 quarantined as drift, the framework change that made the refused one possible, and how each fixture was made.

## 1. What was decided

After W40, four files in backfill windows 2 to 4 still sniffed to `<none>`, which counts as drift and quarantines the run:

- A: two files in the pre-2009 SDU markup, a 2008 Staatscourant article (root `<stcart>`, run 21) and `stb-2006-390` (root `<staatsbl>`, run 25);
- B: `kst-36625-1` (run 25), a budget paper exported from a ministry's editing tool (root `<tan:document>`);
- C: `stcrt-2025-33221` (run 22), an `officiele-publicatie` with no declaration.

The owner chose "teach 2, skip 1": read A and C, and name B and refuse it, so that it counts as a parse failure and not as drift.

The survey found one surprise. The contract's `check_fixtures` requires every name in `schema_versions` to have a fixture that parses, so B, listed there, could never pass the contract suite. The coordinator chose option 1: a separate `refused_schema_versions` list in `source.toml`, with six conditions:

1. the key, with a validator that refuses a name in both lists at config load;
2. `check_fixtures` keeps its rule for declared names, and asks for a `parse_error` fixture, sniffed as that name, for each refused one;
3. `Tally.drift()` treats refused names as known, and an unknown name is still drift for every source;
4. a refused file still counts in `failures.parse`, `failed_snapshots` and `schema_versions`, and never in `schema_drift`, shown by a run-level test;
5. B's fixture is invented and minimal;
6. C's fixture replaces the signer's name with an invented one.

## 2. What changed

- **Framework.** `SourceConfig.refused_schema_versions` (default empty) with the overlap validator; `check_fixtures`' second rule; `_Tally.drift()` over declared and refused names; the run service's docstring; `docs/collectors.md` §2, §5 and §6.
- **A.** A new module, `nl_op/sdu.py`, turns an SDU file into a body in the `officiele-publicatie` vocabulary. It renames `art` and `wart` to `artikel` and the inline `soort` and `grslag`, and leaves out the masthead, the issue data and the issue line's date parts. The parser's own builder makes the provisions, so there is no second renderer. The names are `op-sdu/stcart/1.5` and `op-sdu/staatsbl/axml_1.8`, by root and DTD version.
- **C.** A third rule beside the insolvency one: a Staatscourant `officiele-publicatie` that declares nothing gets `op-undeclared/officiele-publicatie`. The insolvency rule comes first. Review limited the rule to the `stcrt` collection, in the sniff and in `parse`, so the same shape in a Kamerstuk or a Staatsblad file stays `<none>` and drift detection keeps its reach there. A security review then found that a new schema declared in another spelling (single quotes, spaces around `=`, `xsi:schemaLocation`, or past the 4096-byte sniff window) would have passed as an undeclared notice. So the rule now also needs a root start tag that closes in the window with no schema-location attribute, `parse` checks the same, and the sniff reads `noNamespaceSchemaLocation` in either quote style with spaces around `=` (no fixture changed outcome). A second review found that the sniff read the root from a regex over the raw bytes, so a root name in a comment, a processing instruction or a CDATA section, or a namespaced `<x:stcart>`, could get a known name and then fail to parse, hiding drift. The sniff now skips only a BOM, whitespace, processing instructions and comments, and resolves the root's namespace from its own start tag, so it names the root the parser sees. The SDU roots got rule C's gates (no schema location, a start tag closed within the window) and a collection each: `stcart` only in `stcrt`, `staatsbl` only in `stb`; `parse` checks the same. A third review found that the SDU names ignored the DTD version each file names in `frontm/versie/@dtd`, so another version (which may rename `art`, turning articles into text blocks) would have parsed silently. The names now carry the version seen in the source files, `op-sdu/stcart/1.5` and `op-sdu/staatsbl/axml_1.8`; another version or none is `<none>` and refused. The same review gated the W31 insolvency rule like rule C: a list root with a schema location, or a start tag past the window, is `<none>` and refused. The existing insolvency fixtures are unchanged. The new rule is narrower than the decision's wording in one respect: a file that is partly an insolvency list (an insolvency rubriek or configuration, but not the whole rule) stays `<none>`, so a list the repository breaks still shows as drift, as the W31 tests require. A file with another DOCTYPE or an ENTITY also stays `<none>`: it does not declare "nothing".
- **Authoritative.** The owner decided (John, 2026-12-24) that a Staatsblad, Staatscourant or Tractatenblad publication published before 1 July 2009 is not authoritative: its paper edition was the authentic one. `ELECTRONIC_AUTHENTIC_FROM` in `publication.py` applies it by the publication date the parser already reads, not the run date. Only the new pre-2009 fixtures' expected files changed; the 24 earlier ones are unchanged.
- **B.** A root `document` in the `http://www.tangelo.nl` namespace sniffs to `op-refused/tangelo-document`, listed under `refused_schema_versions`. `parse` refuses it: "an editing-tool export, not the publication markup: not read".
- **W40 review notes.** The "extern" rule in `schema_from_location` now also requires the file name `op-xsd-<date>.xsd`; another file name keeps the whole location, so it shows as drift. `docs/sources/nl-op.md` §5 now says that only the 4 `BesluitCompact-1.3.0` refusals moved from drift to parse failure with W40, and that `read_xml`'s refusal holds for a file in an ASCII-compatible encoding (the follow-up "Refuse DOCTYPE and ENTITY in the shared XML reader at the parser" covers UTF-16). The W40 journal now says "whole elements" for the `stcrt_stop_compact_1_3` trim, and carries the same qualification.

## 3. The fixtures and why each was edited or not

No stored metadata record was available for any of them. Each reference therefore carries a minimal record, and its `note` says so.

| Case | Made how |
| --- | --- |
| `stcrt_sdu_article` | An invented article in the pre-2009 Staatscourant markup. |
| `stb_sdu_besluit` | `stb-2006-390`, trimmed by whole elements from 493,179 to 11,003 bytes, cut by the byte offsets of each element so every kept byte is the source's, in order. It keeps the front matter, five articles (`art` with `lid`, `wart` with `wond` and `arttkst`), the nawerk with the signature of the Queen and the ministers in office, and the annex's first requirements with Tabel I. |
| `stcrt_undeclared_aanwijzing` | `stcrt-2025-33221`, byte-identical except for one change: the signer's name in the second `ondertekening` is replaced by "drs. X. Voorbeeld" (condition 6), so the public fixture names no person. |
| `kst_tangelo_export` | Invented and minimal (condition 5): a `tan:document` root in the Tangelo namespace, with a BOM, CRLF line ends and a few HTML-like children. The real file's root carries an official's user name as an attribute, so no part of it was copied. |

## 4. The acceptance result

- The four raw files (acceptance input only, never committed), parsed again with a minimal metadata record: the two SDU files and `stcrt-2025-33221` parse with no blank provision (1, 21 and 1 provisions), and `kst-36625-1` raises `ParseError`. Each sniffs to a name in `schema_versions` or `refused_schema_versions`, so none is drift.
- `lawc replay nl_op`: 28/28, the 24 earlier fixtures unchanged. `nl_bwb` 11/11 and `eu_cellar` 10/10, unchanged.
- `make lint` and `make docs-check` pass, and the targeted tests pass: the contract suite, the config and contract tests for the refused list, the run-level test (`tests/runs/test_refused_schema_versions.py`) and `tests/collectors/nl_op/test_op_w43_shapes.py`.

## 5. What is next

- Re-read runs 21, 22 and 25 with `lawc reparse --all`; each should then show no undeclared schema and be judged on its parse failures alone.
- If more editing-tool exports arrive (the autumn memorandum each year), teaching them needs a reader for their HTML-like tables.

# W40: nl_op reads the formats of backfill run 20

> Purpose: record what nl_op learned from the 143 files backfill run 20 failed to parse (window 1), the decisions behind each change, and what is left.

## 1. What failed

Backfill run 20 failed 143 files. The approved survey grouped them by declared schema:

- 104 `OP/2012-04-13`: the budget papers 37020 and 37060.
- 13 STOP `BesluitCompact-1.3.0`.
- 8 STOP `Kennisgeving` with no version.
- 7 files with SDU's `op-xsd-transitie` URL.
- 1 file with no XSD at all (`kv-tk-2011Z11755`, which declares a DTD).
- 10 `BesluitKlassiek` files, which were already declared. These are the deliberate refusals.

## 2. What changed

- **`source.toml`** now lists five more names: `OP/2012-04-13`, `op-xsd-transitie/2014-05-15`, `stop-uitlevering/1.2.0/Kennisgeving`, `stop-uitlevering/1.2.0/BesluitCompact-1.3.0` and `op-dtd/offpublicatie-1.0`. That makes fifteen. The list is grouped by kind (XSD, STOP, files without an XSD), so a later window adds one line to its group, plus the same line in `test_op_source_config.py`.
- **`inf`** (a subscript, as in `CO<inf>2</inf>-uitstoot`) is now inline. Before, it split its sentence into three lines.
- **`schema_from_location`** has a fourth shape, `<name>/extern/<date>/<file>.xsd`, for a URL. So SDU's URL is named `op-xsd-transitie/2014-05-15`, not kept whole (Q3).
- **The DTD-declared file** is now read. Section 3 has the details.
- **Unchanged:** renvooi and `wijzigactie="verwijder"` are still refused.
- **Long memoranda are accepted as real text** (Q1). Only the outermost `divisie` is a unit. So part B of a budget memorandum is one provision of up to 954,211 characters (kst-37020-XII-2). 23 files have a provision over 100k characters, and 5 have one over 500k. These provisions fit Postgres' tsvector (at most about 218 KB of its 1 MB). Phrase search does weaken past word position 16,383. **Follow-up, not done:** split a large outermost `divisie` into its child divisies. That changes the provision model across nl_op and needs its own review of the expected files.
- **Five golden fixtures:**

  | Fixture | Source |
  | --- | --- |
  | `kst_budget_bill` | kst-37020-M-1, whole |
  | `stcrt_stop_compact_1_3` | stcrt-2026-33728, trimmed by whole elements from 91,218 to 12,422 bytes. The signing official's name is replaced by "drs. X. Voorbeeld". |
  | `stcrt_stop_kennisgeving_unversioned` | stcrt-2026-31060, whole |
  | `stcrt_circulaire_transitie` | stcrt-2019-66458-n1, whole |
  | `kv_tk_questions_dtd` | kv-tk-2011Z11755, whole |

  For the transitie fixture, `stcrt-2026-22795` was rejected because it is a list of entry bans that names private people. The rectification names nobody.

  The metadata records are the ones run 20 stored, read from the blob store, so no new request was made. They were parsed by `parse_metadata` and not edited.
- **Tests:** a new `test_op_run20_formats.py`. The drift case that used the unversioned `Kennisgeving` now uses an unknown unversioned model (`MededelingOnbekend`), so the drift coverage stays (C3).

## 3. The DTD and XML hardening (C1)

The file declares this DOCTYPE, with an empty internal subset:

```
<!DOCTYPE officiele-publicatie PUBLIC "-//Overheid//Officiele publicaties 1.0//NL" "http://standaarden.overheid.nl/op/dtd/offpublicatie.dtd"[]>
```

The shared reader (`nl_bwb/_xml.read_xml`) refuses any `<!DOCTYPE` or `<!ENTITY` anywhere in a file in an ASCII-compatible encoding. Its byte search misses a UTF-16 body, a gap that predates W40; a follow-up, "Refuse DOCTYPE and ENTITY in the shared XML reader at the parser", is filed to close it. That reader is unchanged. nl_op handles the DTD in `publication.without_dtd`, which removes one declaration before the reader sees the file. It removes it only when all of these hold:

- It matches `DTD_DOCTYPE` byte for byte: that public id and that system id.
- It closes at once with `>`, or after an empty `[]`. So it can declare no entity.
- It sits in the prolog: after an optional BOM, XML declaration and whitespace, and before anything else.

Every other byte goes to `read_xml` unchanged. So any second declaration, internal subset, ENTITY, other DOCTYPE, XXE or billion-laughs payload still reaches the hardened check and is refused. The DTD is never read or requested.

The sniff names a file `op-dtd/offpublicatie-1.0` only when the same prolog matches. A file with that exact prolog followed by another declaration is named after the DTD, and then fails to parse (a refusal, not drift).

Evidence is in `test_op_run20_formats.py`:

- `test_any_other_doctype_or_an_entity_is_still_refused`, with 13 cases. They include:
  - the DOCTYPE with an internal subset;
  - the DOCTYPE with an ENTITY;
  - other public and system ids, SYSTEM only, and lower case;
  - the DOCTYPE after a comment;
  - XXE, and billion laughs, each with and without the accepted ids.
- `test_the_accepted_doctype_followed_by_another_declaration_is_refused`.

## 4. Old expected files unchanged (C2)

With the parser change in place and before `--update`, `uv run lawc replay nl_op` matched all 18 existing fixtures. Only the five new cases had no expected file. `--update` wrote only those five, and `git diff` shows no change to any existing `*.expected.json`.

## 5. The 14 expected refusals

The 143 raw files were parsed again with this parser and a minimal metadata record. 129 parse, none with a blank provision, and none is drift. 14 are refused:

- **`BesluitKlassiek`, renvooi:** stcrt-2026-30813, -38132, -24715, -25093, -24293, -41596, -24248.
- **`BesluitKlassiek`, `wijzigactie='verwijder'`:** stcrt-2026-29662 (`Al`), -34914 (`Al`), -34917 (`Li`).
- **`BesluitCompact-1.3.0`, renvooi:** stcrt-2026-39650, -34361, -39627.
- **`BesluitCompact-1.3.0`, `wijzigactie='verwijder'`:** stcrt-2026-39612 (`row`).

A rerun of window 1 should therefore fail exactly these 14 as parse failures, with no drift. Check that 14 stays under the run's 5% failure limit. Now that 14 real samples exist, a unit that reads renvooi can be planned.

## 6. Why old files appear in a recent window (C4)

A backfill selects publications by `dt.modified`, not by publication date. `signals.day_query` builds `... AND dt.modified==<day> AND ...`, and `NlOpCollector.backfill` runs it for each day of the window.

So run 20's window, 2026-06-16 to 2026-12-21, returned some older publications whose record changed in it:

- `kv-tk-2011Z11755`: available 2011-06-06, per its metadata record;
- `stcrt-2019-66458` and `stcrt-2019-66458-n1` (the rectification is available 2021-08-12);
- `stcrt-2022-34971`;
- `stcrt-2025-9836`.

Older formats come with them. This is documented in `docs/sources/nl-op.md` §4.

## 7. Run 21 (window 2)

Backfill run 21 (2025-12-16 to 2026-06-15) failed 110 of 16,862 files and was quarantined
by schema drift only. Parsed again with this branch:

- 58 Handelingen items of 2019 to 2024 declare `op-xsd/2012-1`. Their markup is the
  `handelingen` vocabulary the parser already reads, so one `source.toml` line and a
  byte-identical fixture (`h_tk_handelingen_2012_1`) cover them.
- One transitie file names SDU's acceptance host (`schema.acceptatie.sdu.nl`). The
  "extern" rule already names it `op-xsd-transitie/2014-05-15`; a test pins that.
- 12 `BesluitCompact-1.3.0`, 4 transitie and 2 `Kennisgeving` files already parse.
- 33 are refused (renvooi, or a `wijzigactie` other than `voegtoe`, including a new
  `nieuweContainer`).
- One file, a 2008 Staatscourant article, is in the pre-2009 Staatscourant markup (root
  `<stcart>`, no declaration). It is not taught here: the owner decides after windows 3
  and 4 show how many there are.

The speaker line of this fixture reads `De voorzitter :`, with a space, because the
source breaks the line inside `<naam>` before the colon. The text is otherwise exact;
whitespace handling is unchanged.

## 8. Runs 22 and 25 (windows 3 and 4)

Backfill run 22 (2025-06-16 to 2025-12-15) failed 48 files and run 25 (2024-09-17 to 2025-06-15, the relaunch of window 4) failed 49. Both were quarantined by schema drift only. Parsed again with this branch, neither needs a new `source.toml` name:

- Run 22: 8 parse (7 transitie, 1 `op-xsd/2012-1`) and 39 are refused (25 `BesluitCompact-1.3.0`, 14 `BesluitKlassiek`).
- Run 25: 40 parse (31 `BesluitCompact-1.3.0`, 6 transitie, 3 `Kennisgeving`) and 7 are refused (6 `BesluitKlassiek` with renvooi, 1 `BesluitCompact-1.3.0` with a removed `Al`).
- Three files are still drift, none taught here:
  - `stcrt-2025-33221` (run 22): the `op-consolidated` vocabulary under a root `<officiele-publicatie>` with no declaration;
  - `stb-2006-390` (run 25): the pre-2009 Staatsblad markup (root `<staatsbl>`), a sibling of run 21's `<stcart>`;
  - `kst-36625-1` (run 25): the Najaarsnota 2024 exported from a ministry's editing tool (root `<tan:document>`, HTML-like tags).

Windows 1 to 4 cover every publication whose record changed from 2024-09-17 to 2026-12-21. Four files across them are in a shape nl_op does not read. The owner decides whether they are taught in W40, in a separate W40b, or left, in which case runs 21, 22 and 25 stay quarantined.

## 9. Next

- Release, then re-read windows 1 to 4 on the server (`lawc reparse nl_op --run N --all` for runs 20, 21, 22 and 25). Expect 14, 33, 39 and 7 refusals. Run 20 then has no drift; runs 21, 22 and 25 keep the drift of their four files unless the owner's decision covers them.
- Later windows may add formats. Each new STOP version or XSD URL with a known vocabulary is one `source.toml` line, one pinned name and ideally one fixture.
- Open owner questions:
  - a renvooi unit;
  - splitting long memoranda.

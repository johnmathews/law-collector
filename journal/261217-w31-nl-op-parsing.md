# W31: nl_op parses the Staatscourant formats of hand run 3

> Purpose: record what hand run 3 of nl_op on the home server could not parse, what each
> group turned out to be, the outcome chosen for each and why, how the fixtures keep
> personal data out of the public repository, and what review round 1 changed (§5).

## 1. What happened

Hand run 3 of `nl_op` (2026-12-17, 08:06 to 08:21 CET, two-day lookback) fetched 648
publications, parsed 431 and failed 217 (33%, against the 5% that quarantines a run).
Every failure was a Staatscourant publication that `parse` refused on its schema. The
run's stats hold the first 50 failures; all 217 were found as the run's `xml` fetches
(`fetch_state` rows of source 4 fetched during the run, matched to their `metadata`
fetch by URL) whose sha256 no `staged_item` of run 3 references. The 1,296 raw files (648
XML and 648 metadata records) were copied off the server with the worker's blob store,
sha256 checked, read only, and kept out of git.

## 2. The groups and their outcomes

| Group | Count | What it is | Outcome |
| --- | --- | --- | --- |
| `oproepingen_schema_2014-04-22_hoofdstroom.xsd` | 85 | oproepingen: bailiffs' public notices (KBvG) | declared as `oproepingen_schema_hoofdstroom/2014-04-22`; parses |
| `oproepingen_schema_2014-04-28_hoofdstroom.xsd` | 48 | oproepingen: courts' notices, estates, the tax authorities' notices | declared as `oproepingen_schema_hoofdstroom/2014-04-28`; parses |
| the same 2014-04-28 XSD by repository URL | 20 | oproepingen: guardianship orders, tax bailiffs' notices, divorce notices | the same version; parses |
| `.../schema/op-xsd-2012-3` | 37 | agencies' and ministries' Omgevingswet permit notices | declared as `op-xsd/2012-3`; parses |
| `.../schema/op-xsd-2012-2` | 2 | royal honours | declared as `op-xsd/2012-2`; parses |
| no schema, `officiele-publicatie` | 21 | the courts' weekly insolvency lists, one per court | recognised by their metadata, named `op-undeclared/stcrt-insolventies`; parses (§5) |
| no schema, STOP | 4 | LVBB deliveries: three notices of nature-protection decisions (Natura 2000), one ministerial regulation | new STOP reader; declared as `stop-uitlevering/1.2.0/Kennisgeving-1.3.0` (3) and `.../BesluitKlassiek` (1); parses |

**Nothing is skipped.** The coordinator's rule was that a logged skip fits only items
that are neither legislation nor notices, and every one of the 217 is a notice or a
regulation with real text. The owner decided that oproepingen are collected and served
like any Staatscourant notice.

**Why declaring the schemas was enough for five groups.** The oproepingen and 2012
schemas use the same elements as `op-consolidated` 2014 (`zakelijke-mededeling`,
`circulaire`, `artikel`, `al`, `al-groep`, `lijst`, `table`, `illustratie`, `nadruk`,
`extref`): an inventory of every element and attribute in the 192 files found nothing
the builder does not already render.

**One name per version.** The 2014-04-28 oproepingen XSD appeared as a bare file name
and as its repository URL. The run tallied them as two schema versions, so the same
format would have needed two entries in `source.toml`. `schema_from_location` now reads
a bare `<stem>_<date>_<variant>.xsd` as `<stem>_<variant>/<date>`, which is the
`<directory>/<version>` the URL of that file gives, and a 2012 URL
`.../schema/<name>-<year>-<n>` as `<name>/<year>-<n>`. Any other shape still stays whole,
so new drift still shows.

**No schema (attempt 1, replaced in §5).** The insolvency lists have no
`noNamespaceSchemaLocation` at all. Attempt 1 let any `officiele-publicatie` file without
one parse with a null version. The run service does not tally a null version, so such a
file was never counted as drift. Review round 1 rejected that; §5 has what replaced it.

**STOP through the same builder.** STOP's text elements correspond one to one to the
`officiele-publicatie` elements the builder knows. `stop.py` copies the text tree,
renaming them (`Artikel` and `WijzigArtikel` to `artikel`, `Kop`, `Nummer`, `Opschrift`,
`Lid`, `LidNummer`, `Al`, `Lijst`, `Li`, `LiNummer`, `Noot`, inline `i`, `b`, `u`,
`ExtRef`, `IntRef`...), and drops the masthead. Elements without a counterpart keep their
STOP name and render as lines; none is a unit. A second builder for STOP would have had
to repeat every rendering rule. Run 3's ministerial regulation (480 KB) gives the
preamble, `artikel-I` (the amending article with the replaced articles inside it),
`artikel-II` and a closing block with the explanatory note. `source_format` is
`stop-xml`, so a consumer can tell the two shapes apart. Attempt 1 named a STOP file by
the delivery's `schemaversie` alone (`stop-uitlevering/1.2.0`); §5 adds the text model.

## 3. Personal data

The oproepingen and insolvency lists name private people, often with a date and place
of birth or a last address, and the metadata of many carries `OVERHEIDop.persoonsgegevens`
(initials, prefix, surname, date of birth). They are served on the owner's decision;
takedowns are honoured through the existing withdrawal path. The
`persoonsgegevens` entry itself is stored but not served. It is in the metadata blob in
Garage, in the staged item and in `expression.source_metadata["record"]`, and nothing in
`src/lawc/api` reads `source_metadata` (grep, 2026-12-17). The owner decided to keep it
stored. Attempt 1 said the expression's record was served; that was wrong. A follow-up on the GDPR position before the paid
launch is logged by the coordinator. `docs/sources/nl-op.md` §2 says this.

No real person's data is committed. Of the seven new fixtures, two are byte-identical
recordings that name no person: Rijkswaterstaat's dredging report (`stcrt-2026-44850`,
which names a port company in its metadata) and the Natura 2000 notice in STOP
(`stcrt-2026-45148`). The other four (bailiff's notice, guardianship notice, royal
honours, insolvency list) are written for the repository. Their identifiers are
`stcrt-2026-90001` to `-90004`, and every name, address, date of birth, case and dossier
number in their XML and metadata record is made up (`Voorbeeld`, `Testpersoon`,
`Proefstraat 1 1234AB Voorbeeldstad`, `01/01/2000`). Their element structure and other
metadata follow notices of run 3. Their XML is therefore not byte-identical, and each
reference's `note` says so. Invented identifiers were chosen over the real ones because a
real identifier points to the real notice about a real person. Before committing, the
fixtures were searched for every name, address and number of the notices they were
modelled on. Only "Visserij" matched, inside the ministry's name. The seventh, added in
§5, is run 3's ministerial regulation (`stcrt-2026-45311`). It was trimmed from 480 KB to
12 KB by cutting whole elements out, so every kept byte is the source's, in order. It
names only the signing minister.

## 4. Verification

Red first, before any source change (`test_op_staatscourant_formats.py` and the pin in
`test_op_source_config.py`): 17 failed. Four schema spellings failed on
`assert 'oproepingen_...ofdstroom.xsd' == 'oproepingen_...om/2014-04-22'` (and `-28`,
`op-xsd/2012-2`, `op-xsd/2012-3`). The sniff failed on
`assert None == 'stop-uitlevering/1.2.0'`. The fixture parses raised
`ParseError: stcrt-2026-90001 declares the schema
'oproepingen_schema_2014-04-22_hoofdstroom.xsd', which nl_op does not know`, the same
for the other schemas and `declares the schema None` for the insolvency list. Both STOP
parses raised `ParseError: not an officiele-publicatie: the root element is
<{.../lvbb/stop/uitlevering/}OfficielePublicatie>`. The refusal of an empty STOP delivery
failed on `Regex pattern did not match. Expected regex: 'no text'`. The pin failed on
`Right contains 5 more items, first extra item:
'oproepingen_schema_hoofdstroom/2014-04-22'`. `lawc replay nl_op` gave `10/16 fixtures
match`, with each new case failing on those errors.

After: the 123 nl_op tests pass, and `lawc replay nl_op` gives 16/16. The old expected
files did not change. All 648 raw files of run 3 parse with the shipped parser and
`source.toml`, none with a blank provision, and the sniff agrees with `parse` for every
file. The 431 that parsed in the run give the same 2,885 provisions, compared by MD5 of
each provision's text against the run's `staged_item` documents.

## 5. Review round 1: drift must see every format

The review accepted the parsing and the fixtures and asked for one principle to hold:
drift detection is how the service notices a format change, so no file may be accepted
without being counted.

**Insolvency lists only, by name.** `declared_schema_version` now never returns None.
It calls `publication.schema_version(raw)`, which returns what the file declares. For a
file that declares nothing, it returns `op-undeclared/stcrt-insolventies` when the
reference shows a court's insolvency list, and `<none>` otherwise. The first name is in
`source.toml`; `<none>` never is. The run service compares names by membership in
`schema_versions` (`_Tally.drift`), so `<none>` is drift and quarantines the run, and
`parse` refuses the file ("declares no schema"). An insolvency list is recognised by
three things together: collection `stcrt`, rubriek "faillissement, surseance van
betaling of schuldsanering", and the master configuration
`MC-OEP-StcrtOprofJurKenFail-Web`. Each holds for exactly the 21 lists among run 3's 648
files. All three are required, so a list whose configuration changes becomes drift and
is read before it is accepted. The configuration's version (`1.13`) is not part of the
match. The sniff reads the reference's hints, which `fetch` fills before the run calls
it, so no new request is needed. `service.py` is unchanged.

**STOP: both layers in the name.** The text model has its own `schemaversie`
(`Kennisgeving` 1.3.0). Run 3's regulation's `BesluitKlassiek` has none at all, so the
version alone could not be required. The name is
`stop-uitlevering/<delivery>/<text model>[-<version>]`, with `<none>` for a missing
layer: `stop-uitlevering/1.2.0/Kennisgeving-1.3.0` and
`stop-uitlevering/1.2.0/BesluitKlassiek`. Both are declared. A new delivery version, a
new text-model version, a text model without its version, and a new text model are each
drift. The text model comes after metadata of any length (run 3's regulation has 2.8 KB
of it), so the sniff parses a STOP file whole rather than reading a fixed number of
bytes. The contract needs a fixture per declared name, so the regulation became the
fixture `stcrt_stop_regeling` (§3).

**Renvooi: refused, not flagged.** `VerwijderdeTekst` and `NieuweTekst` mark deleted and
inserted words in an amendment. Read as plain text, the deleted words would sit beside
the new ones, and the provision would say something the regulation does not. A flag
would publish that text anyway. Dropping the deleted words would need a sample to check
against, and run 3 had none. A file with either element is a `ParseError` naming it, a
visible failure in the run.

**Red first (attempt 2), 19 failed.** The 2 refusals of an insolvency list without a
body or text passed on the old code too: it already refused those on structure. They
guard the new path.
- The pin failed on `Right contains 2 more items, first extra item:
  'stop-uitlevering/1.2.0/BesluitKlassiek'`.
- The sniff failed on `assert 'stop-uitlevering/1.2.0' == 'stop-uitleve...sgeving-1.3.0'`.
- The insolvency parse failed on `assert None == 'op-undeclared/stcrt-insolventies'`.
- The four non-insolvency variants (another rubriek, another configuratie, no
  configuratie, another collection) failed on `assert None == '<none>'`.
- The run tally failed on `assert {} == {'<none>': 1}`.
- The recorded regulation failed on `assert 'stop-uitlevering/1.2.0' ==
  'stop-uitleve...sluitKlassiek'`.
- The invented regulation raised `ParseError: stcrt-2026-45148 declares the schema
  'stop-uitlevering/1.2.0', which nl_op does not know`.
- The delivery-version cases failed on `assert 'stop-uitlevering/9.9.9' == ...` and,
  without `schemaversie`, on `assert None == 'stop-uitlevering/<none>/BesluitKlassiek'`.
- The text-model cases failed on `assert 'stop-uitlevering/1.2.0' ==` the
  `Kennisgeving-9.9.9`, `Kennisgeving` and `BesluitCompact-1.3.0` names.
- The delivery without text failed on `assert 'stop-uitlevering/1.2.0' ==
  'stop-uitleve.../1.2.0/<none>'`.
- Both renvooi cases failed on `DID NOT RAISE ParseError`.

`lawc replay nl_op` gave `16/17` (the new fixture had no expected file).

**After.** 137 nl_op tests pass, and `lawc replay nl_op` gives 17/17. Two expected files
changed, in `schema_version` only: the insolvency list (null to
`op-undeclared/stcrt-insolventies`) and the STOP notice (to `.../Kennisgeving-1.3.0`).
Over all 648 raw files of run 3:
- all parse;
- the sniff gives no name outside `source.toml`, so a re-run would show no drift;
- the sniff agrees with `parse` for every file;
- the 21 lists are `op-undeclared/stcrt-insolventies`;
- the STOP files are 3 `Kennisgeving-1.3.0` and 1 `BesluitKlassiek`;
- the 431 give the same 2,885 provisions as the run staged.

## 6. Review round 2: the root, the rubriek and `wijzigactie`

Two gaps remained, both found in review.

**The insolvency name came from the metadata alone.** An HTML error page, other XML or a
moved root under an insolvency list's hints was named `op-undeclared/stcrt-insolventies`.
It was declared, so not drift, and failed only at parse. At 21 of 648 (about 3%), the
lists could fail every run under the 5% limit and nobody would notice. Now the name needs
the file's first element to be `<officiele-publicatie>`, read from the first bytes past
any BOM, declaration, DOCTYPE or comment. Anything else is `<none>`, which is drift.

**Rubriek: all entries, not the last.** `_Record.by_scheme` kept the last `DC.type` of a
scheme, so a second rubriek decided by position. Matching on any one entry was the other
option offered. Both accept a list that also carries another rubriek. The rule now
requires at least one rubriek entry, and every one of them must be the insolvency
rubriek. That is the strictest of the three: a new combination is drift and is read
before it is accepted. Run 3's 648 files each have at most one rubriek.

**`wijzigactie`: refused, not dropped.** STOP marks a whole element inserted or removed
with `wijzigactie`. `_renamed` keeps no attributes, so a `verwijder` element read as
current text. An element with any value other than `voegtoe` is now a `ParseError` naming
the value. I chose that over dropping `verwijder` elements for the reason given for
`VerwijderdeTekst`: dropping needs a sample to check against, and run 3 had only four
`voegtoe` rows. An unknown value is refused too.

**Red first, 7 failed.**
- The four bodies under insolvency hints (HTML error page, other XML, body without its
  root, another root) failed on `assert 'op-undeclare...-insolventies' == '<none>'`.
- Rubriek "other, then insolvency" failed on the same line.
- `verwijder` and `vervang` failed on `DID NOT RAISE ParseError`.

These passed on the old code too, and guard the new rule: the other four rubriek cases
(one insolvency entry, two, insolvency then another, none), where the last entry already
decided correctly, and `voegtoe` still parsing.

**After.** 149 nl_op tests pass, and `lawc replay nl_op` gives 17/17 with no expected
file changed. All 648 files give the same counts as in §5: all parse, no drift, and the
431 give the same 2,885 provisions.

## 7. Left open

- `OP/2020-10-12` has no file in run 3; its fixture (`h_tk_opening`) still covers it.
- Other STOP versions, and other text models (`BesluitCompact`, a `Rectificatie`), were
  not seen. Each is drift until a sample has been read. So is renvooi, which is refused.
- The GDPR position on serving the oproepingen, before the paid launch (coordinator).

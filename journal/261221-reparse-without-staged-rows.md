# The re-parse no longer depends on run N's staged rows

With the staging retention at 3 days, eu_cellar's run 7 is past the cutoff. Its 72,597
staged rows survive only while run 16 holds eu_cellar's run lock. Once it frees, the
hourly retention deletes them, about 20,000 an hour, maybe before `lawc reparse eu_cellar
--run 7` starts. The coordinator's gate asked whether the re-parse still selects the
right references then.

## What a test found

Run 7 has no complete `failed_snapshots`, so its re-parse selects by elimination
(`key`). It skipped the references run N staged by reading its `staged_item` rows. With
the rows gone, a published reference fell through to the key check, and another
unreferenced file with the same key stored during run N became a "new version". In
the test that file failed to parse and quarantined the whole re-parse. A file that
parses would be worse: its text would be published over the right one.

## The fix (key mode only; the recorded path is unchanged)

- A reference with no recorded failure is run N's own (`skipped_published_by_run`)
  when its expression carries run N's id, or when a published file of it was first
  stored within run N (`started_at` to `finished_at`, inclusive). A failure writes no
  expression and its file is referenced by none, so neither signal skips a failure.
- A file paired by key is a new version only if it is newer than every published file
  of the expression. Otherwise an in-place update after run N would turn the older,
  now unreferenced file into a stale new version.
- A run that did not publish is refused by elimination once it holds fewer staged
  documents than it parsed. Its good documents were never published, so nothing else
  tells them from its failures.

## Run 7, measured (read-only, 2026-12-21)

- 71,651 of the 72,597 files run 7 staged were first stored during run 7. 72,581 of its
  expressions still carry run 7's id (run 15 re-tagged 16). Run 16's publish will
  re-tag those it observes.
- The 946 files first stored before run 7 all still carry run 7's id.
- The residual case: such a reference, re-tagged, colliding by key with one
  unreferenced ZIP stored during run 7. Counted from sha256-checked copies of the 464
  unreferenced ZIPs stored up to run 7's finish (415 have a key, all distinct): none of
  the 946 references shares a key with any of them.

## Tests

- eu_cellar: run 7's shape and the key collision, with the rows kept or pruned (the
  collision fails on main); a failed new version, kept or pruned; an in-place update
  after run N (fails without the "newer" rule).
- Toy source: none, half or all of run N's rows deleted; the window's two bounds; files
  and expressions of another run; the refusal of a run that did not publish.

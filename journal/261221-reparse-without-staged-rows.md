# The re-parse no longer depends on run N's staged rows

With the staging retention at 3 days, eu_cellar's run 7 is past the cutoff. Its 72,597
staged rows survive only while run 16 holds eu_cellar's run lock. Once it frees, the
hourly retention deletes them, about 20,000 an hour, maybe before `lawc reparse eu_cellar
--run 7` starts. The coordinator's gate asked whether the re-parse still selects the
right references then.

## What a test found

Run 7 has no complete `failed_snapshots`, so its re-parse selects by elimination
(`key`). It skipped references run N staged by reading its `staged_item` rows. With
the rows gone, a published reference fell through to the key check, and another
unreferenced file with the same key stored during run N became a "new version". In
the test, that file failed to parse and the whole re-parse was quarantined. With the
rows present nothing went wrong.

## The fix

In key mode, a reference with no recorded failure whose published file was stored
during run N is run N's own (`skipped_published_by_run`). Run N fetched those bytes:
either it staged them, or a later run published the same bytes. Either way there is
nothing to re-parse. A failed new version of an expression published earlier keeps its
path, because its published file predates run N.

On run 7's data (read-only), 71,651 of its 72,597 staged files were first stored during
run 7. The other 946 were stored by earlier eu_cellar runs and still go through the
published check; only a key collision with one of the 411 unreferenced ZIPs stored in
run 7's window could misfire there.

## Tests

- eu_cellar, run 7's shape, with the rows kept or pruned: the same selection, and the
  verdict is publishable.
- eu_cellar, the key collision: no new version, publishable. It failed before the fix.
- Toy source, none, half or all of run N's rows deleted: the same selection.
- Toy source, published files that predate run N: these are not counted as run N's own.

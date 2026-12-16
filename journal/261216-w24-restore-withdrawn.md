# W24: Restore a withdrawn work that is seen again

> Purpose: record why W24 lets a later sighting lift a source withdrawal, the choices it
> made, and what it leaves alone.

## 1. The gap

W20 makes `nl_op` withdraw a work only once its XML answers 404 or 410. The repository
replaces a publication by removing it and adding it again minutes later, and inside
that gap the XML can answer 404. So a run in the gap still tombstones the work
(`source_withdrawn`, one `withdrawn` event). Until now `Applier._document` then skipped
every later document of the work (`skipped_withdrawn`). The re-added publication was
never collected again, and only a manual fix brought it back.

## 2. The rule

A staged document whose work is tombstoned restores the work when it was retrieved
strictly after the withdrawal was staged. This mirrors the existing superseded-withdrawal
rule: a withdrawal staged before a newer retrieval does not apply. Whichever
observation is later wins, on the same wall clock (`staged_item.created_at` against
`retrieved_at`). The withdrawal is lifted (its tombstone row deleted), the document is
applied as usual, and the work is announced.

- **The time of a withdrawal.** It is the withdrawing run's `staged_item.created_at`
  for the work. The retention job deletes those rows after 14 days, so after that it is
  the tombstone's `withdrawn_at`. That is the publish time and never earlier, so the
  fallback can only refuse a restore, never let an older copy through.
- **Why not `withdrawn_at` always:** a held run is published days after it staged its
  withdrawal. A later run's copy retrieved in between is newer than the withdrawal but
  older than `withdrawn_at`, and would reopen the gap.
- **W6's tests stay as they are.** `test_a_withdrawn_work_is_not_brought_back` stages
  its withdrawal after the copy was retrieved, so the copy is older and still skipped.
  That is the case the rule exists to keep.

## 3. Decisions

- **Event kind: `added`, scope `work`.** It is what a first sighting emits. A client
  that deleted the work at `withdrawn` needs exactly "a work to fetch". Its `version`
  and `provenance` point at the work's current version in the document's language once
  the document is applied: the one in force on the run's date, or the document's own
  if none is in force yet (gate round 1: it first named the restoring copy even when
  that copy ended as history, or was replaced by a newer same-date copy in the run).
  `ChangeKind` is an external contract (API, webhooks), so W24 adds no kind. The event
  carries `details.restored = true`, which the pipeline uses to keep the event first and
  which an operator can query. The API serves no `details` key directly, so its schema
  is unchanged. The `withdrawn` event already sent stays; the feed serves the work's
  earlier events again, so a client reads `added`, `withdrawn`, `added`.
- **Exactly one `added`, first.** The event goes ahead of the document's own events, so
  a correction made while the work was gone follows it. If the document is the first in
  its language, its own `added` becomes the restore event rather than a second one.
  `_retract` and `_events_after`, which take back and reorder a run's versions, leave
  it in place. Without that, a same-date newer copy, or an earlier version later in the
  run, dropped or moved it (checked by disabling each guard: 2 and 1 tests fail).
- **Expression tombstones.** A work withdrawal writes only the work's tombstone, so
  for nl_op lifting it is enough for the document to be visible. A version that was
  also withdrawn on its own has its own tombstone, and `_existing_expression` would
  still skip the document. So the restore also lifts the tombstone of the version the
  document matches, when it is `source_withdrawn` and older than the document. Other
  versions' tombstones stay, because the document does not show them again.
  Expression-only withdrawals (the work still visible) keep W6's behaviour, and W6's
  `test_a_withdrawn_expression_is_not_brought_back` pins it.
- **Takedowns.** A `takedown` tombstone, on the work or on the version the document
  matches, blocks the restore whatever the retrieval time. Then nothing is lifted and
  the document is `skipped_withdrawn`.
- **A takedown filed while the source has the work withdrawn** (gate round 1,
  blocking). `takedown()` used to return False for any tombstoned target, which was
  harmless while source withdrawals were permanent. With W24 the takedown was lost and
  the next sighting republished the work. Now:
  - a `source_withdrawn` tombstone on the target (work or version) is taken over in
    place: reason `takedown`, `run_id` NULL, the owner's note, `withdrawn_at` kept;
  - a version of a withdrawn work gets its own takedown tombstone, which outlives a
    restore of the work;
  - an existing `takedown` still returns False and writes nothing.

  Neither new case emits a `withdrawn` event. Clients already got one for everything
  hidden, and the feed promises exactly one per withdrawn item. A version taken down
  while its work is hidden needs no event either: a restore announces the work, and the
  client reads it without that version.
- **All or nothing.** The restore checks every tombstone before deleting one, so a
  takedown or a newer version withdrawal never leaves a half-restored work.
- **A withdrawal and a re-add in one run cancel out** (gate round 1). If the lifted
  tombstone was written by the same run, the withdrawal is taken back as superseded:
  its pending `withdrawn` event and its `withdrawn` count go, and
  `superseded_withdrawals` goes up. No restore `added` is emitted, because clients
  never saw the work leave. This matches the reverse order, where the copy comes first
  and the withdrawal is already superseded.
- **A held withdrawal released after a restore** is already handled by the superseded
  rule: the restoring copy moved the work's `retrieved_at` past the withdrawal's
  staging. A test pins it; it was green before the code changed.
- **The changed share.** A restored work was hidden, so it is not in the hold rule's
  denominator. It is marked like a work the run creates (`mark_created`) and never
  counts as a change, so the share stays at most 100%.

## 4. Not done, and why

- **No note in `nl_op/collector.py`.** Round 1 added four docstring lines there. Once
  committed, they made `docs/collectors.md` (which covers `src/lawc/collectors/**`)
  due under the stamp gate, outside W24's footprint. The point lives in
  `docs/sources/nl-op.md` §3 and `docs/pipeline.md` §7, so the file is back as it was.

- **The restore event's insert index** is taken before the document is applied. A run
  that stages doc(V2), then a withdrawal of the work, then doc(V1) could place it
  wrongly among V1's and V2's events. nl_op yields one reference per publication per
  run, so this cannot happen today. The coordinator chose to leave it.

- **No `restored` counter in `ChangeSummary`** (decided by the coordinator). A restore
  shows in `events["added"]` with `details.restored`, which the soak can count, and in
  the log line `work ... restored`.
- **`docs/api.md` §7.6** says a withdrawn work keeps only its `withdrawn` events. That
  stays true while it is withdrawn; the line on a restored work's history goes in W25.
- No migration, setting or dependency. The tombstone row is deleted rather than marked,
  because a lifted tombstone would need a column (a migration).

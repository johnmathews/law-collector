# A small first batch for each new source

An unknown mark in the EU files had made 47,052 published texts wrong. The owner's rules for new portals say: publish
a small batch first, and the rest only after that batch passed. Until today nothing enforced it. Now the publish does
([pipeline §2.2](../docs/pipeline.md#22-the-first-batch-of-a-new-source)).

**Decisions**

- **The check is in the transaction that publishes,** not only in the health rules. A verdict can come from another provider or from
  days ago. The publish and `lawc release` are the only two places that make a document public, and a test keeps it so.
- **The health rules know the reason too.** A run that they call publishable heals an open incident, so a limit that
  only the publish knew would have closed incidents of a run that published nothing.
- **A document is a work.** Withdrawn ones do not count. The count is of what is public after the run, so many small runs
  together cannot pass the limit either.
- **All or nothing.** A run over the limit publishes none of its documents. Its first 200 would be a batch that nobody chose.
- **The three sources of milestone 1 have no limit,** by name, in one list. They were public before, and their publishes make no
  extra query.
- **The command looks at what the tables know:** differences, texts that were not compared, unknown marks. It refuses while
  one is open. The sample of 50 comparisons and the 20 hard cases are the owner's to judge, so they go into the reason.
- **No command takes a release back.** To stop a source, switch it off.

- **The batch of a source with daily copies is a part of its oldest copy.** Without that, the limit would have cost the
  oldest copy: a whole one is held, closing it gives the copy up, and a batch from a later day puts the older texts out of
  reach. `read-copies --works` reads some documents and leaves the copy to be read. The review found this before any source
  reads its copies (2027-01-02).
- **`lawc batch show` lists the batch by name,** because the owner judges documents, not ids.

**What changes for the owner.** The alert "run held for review" no longer says that too much changed, since a run can now wait for
another reason. The status of a source says so too. The number of texts that nothing read a second time can go up once: one withdrawn
version of any source had made that count 0. The dashboard has words for the new one. Both files must be copied to the home server.

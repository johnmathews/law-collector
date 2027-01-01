# 2026-12-31: what a repair proves, and what the agent found without one (W81)

**Why.** Three things went wrong or could:

- An agent without a fix had no way to hand over what it found. The report of the first session was its
  last text, cut at 2,000 characters, and only `lawc agent show 1 --full` printed it.
- `evidence/failing/` held good files when the run had none that failed, so the agent looked for a fault in them.
- A patch that only changes an address passes every old fixture. It would have been called a fix that passes
  every golden fixture.

**Decisions**

- **A tool `report_findings`** takes the report of `propose_patch` without a patch. It gives no new access, and
  the table did not change: the report stands where a patch would.
- **The owner reads it with `lawc agent list` and `lawc agent show N`.** The incident and the alert name the
  commands. The text goes into no pull request, alert or metric, because it can quote a portal.
- **Failing files are only those that failed.** Each fault that stopped the run has one before the rest. Others are
  in `evidence/staged/`. A web page that came in place of a document is in neither.
- **Without such a file the task says so,** with our own counts, and asks for no fixture.
- **Only a new fixture made from a failing file proves a repair,** byte for byte, and only when the old code shows
  the fault on it. Any other patch that passes is a draft, "not proven".
- **Each fault that stopped the run needs its own proof.** Downloads have none, so with them a patch is a draft.
- **A tool `add_fixture` copies the file.** `Read` shows no byte order mark and no carriage return, and 16 of 28
  `nl_op` fixtures have one, so an ordinary correct repair would have ended as not proven.

**Kept out**

- "Too few documents" is no kind of fault here: every source has `volume_min` 0, so that check cannot fail.
- A patch cannot hold a binary file, so a repair for the EU's Formex files (ZIP) stays a draft. A person adds
  the fixture.
- A patch over 512 KiB is refused, so three of the 11 `nl_bwb` fixtures could not come from an agent.
- A fixture for each failing file is not asked for: it would make drafts of ordinary repairs. The pull request names
  the files without one.

**What the reviews found**

- **A patch without a change of code could be called proven:** a new fixture passed with the old parser too. Now
  the host replays it with the old code first.
- **Five unreadable files left no room for the one with the blank title,** and blank files beyond the fifth were
  named "read well".
- **A `.meta.json` completed by hand could prove a wrong repair.** Without its hints the old code refuses good files
  too. So a run keeps the whole reference of its first five unreadable files, and the old code must fail for the
  reason that the run recorded.
- **The tool took files that then blocked the patch,** and the agent could not take one back. Now it can.
- **Two task texts said something false:** a 404 that can have ended the run was called smaller, and files with a blank
  field were looked for among the failed documents.

**Findings of the security check**

- **Any new fixture counted as proof at first,** also one that the agent made up. Now it must be a file that
  failed in the run.
- **A fixture could expect the fault itself.** A file with a blank title was read, so a fixture that expects the
  blank passes with any patch. Now what stopped the run must be gone from the expected document.
- **An error could imitate our words.** The reason of a run that ended early quotes the run's error. A
  portal's text in it could look like our sentence about unreadable files, and so change the agent's task.
  Such a run now has one failed check, whatever follows.
- **A file that was read could prove a repair of unreadable ones.** An incomplete `.meta.json` stopped the old code
  on it. Now the run's own stage says which files failed to parse.
- **A version counted when only the expected document had it.** Now the old code must give it, when it gives a
  document at all.
- **One schema version's text could hold another's,** and removing the short one first left words behind. The
  longest goes first now.

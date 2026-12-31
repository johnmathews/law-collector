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
- **The owner reads it with `lawc agent show N`.** The incident and the alert name the command. The text goes into
  no pull request, alert or metric, because it can quote a portal.
- **Failing files are only those that show the fault.** Others that the run read well are in `evidence/staged/`. A web
  page that came in place of a document is in neither.
- **Without such a file the task says so,** with our own counts, and asks for no fixture.
- **Only a new fixture made from a failing file proves a repair,** byte for byte. Any other patch that passes is a draft, "not proven". This also holds when
  there were failing files and no fixture came with the patch.

**Kept out**

- "Too few documents" is no kind of fault here: every source has `volume_min` 0, so that check cannot fail.
- A patch cannot hold a binary file, so a repair for the EU's Formex files (ZIP) stays a draft. A person adds
  the fixture.

**Three findings of the security check**

- **Any new fixture counted as proof at first,** also one that the agent made up. Now it must be a file that
  failed in the run.
- **A fixture could expect the fault itself.** A file with a blank title was read, so a fixture that expects the
  blank passes with any patch. Now what stopped the run must be gone from the expected document.
- **An error could imitate our words.** The reason of a run that ended early quotes the run's error. A
  portal's text in it could look like our sentence about unreadable files, and so change the agent's task.
  Such a run now has one failed check, whatever follows.

# W86: the marks of a deletion, and a reader that changes

**Date:** 2026-12-31

## What was done

- The reader of consolidated EU files follows the marks around what a later act deleted
  (`changes.py`). An article, recital or annex keeps its number and a line that names the act;
  a smaller part goes without one. The owner chose the line over leaving the article out.
- A table row gives each value at the place of its column, by the number the file gives the cell.
- The data that a file holds about itself is not text.
- Publishing tells a change of the reader from a change of the law
  (`lawc.pipeline.read_again`).
- The API gives the act and, where our versions can tell, the start of the deletion. The change
  feed can leave corrections out.

## Decisions

- **The parser leaves a deletion out, not the renderer.** The marks do not follow the elements:
  388 of 2.66 million deletions with text begin in one element and end in another. A parser
  target sees the marks and the elements in one stream, so the rest of the reader did not change.
- **A mark without an end refuses the file.** Guessing where it ends would either hide law in
  force or show what is gone.
- **The version before is read again, not compared by a version number of the reader.** A number
  says that the reader changed, not which difference it made. Reading the stored file again answers
  that for each provision, and a real change beside it stays a change.
- **The order of changes comes from the id of the mark.** It begins with the step of the
  consolidation. The EU numbers its steps by the date from which a change applies, not by the date
  of the act: 2017/625 stands after 2019/1091 in the TSE regulation, because it applies from
  14 December 2019. Within a step the file's list of acts decides.
- **A corrigendum counts from the act that it corrects.** In the French 32017R0373 a corrigendum of
  2020/469 corrects an appendix that 2021/1338 had deleted. By its own step it would have
  brought the appendix back.
- **Articles of one number that followed each other share one path.** Otherwise a deletion would move
  the paths of articles that nobody changed.
- **What is unclear is a change, never a correction.** A false change costs a customer a look, a
  hidden one costs them the law. A test goes through all small laws to hold the rule.
- **A removal is the law's only when the law took the provision away.** A path can also
  go because two readings give a provision different paths. The event of the provision itself then
  tells what the law did.
- **The change that gives a unit its number also dates it.** Annex 6 of 42010X0630(04) became Annex 5
  when the old Annex 5 went; only the mark around the "5" says so.
- **The events of a version begin with its removals,** so a path that is in use again is not lost.
- **A file that cannot be read a second time does not stop the document.** Its differences go out as
  changes, and the run counts them. A store that is away has failed the document before.
- **`deleted_since` is worked out when it is asked for.** It depends on the versions before, and
  one of them can arrive or be corrected later.
- **The act's name comes from the file,** which gives the title of every act it merges, in its own
  language. 18 of 7,324 names differ between two files of one law ("Delegierte verordnung"), so in
  rare cases a line can change without a change of the law.

## Checked

Every consolidated file at hand (12,294) was read with the new reader, and its words compared with
those of the file outside the marks by a program that shares no code with the reader.

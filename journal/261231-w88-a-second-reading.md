# W88: does our text say the same as the source's file?

31 December 2026.

**Why.** Every check of a run asked whether a file came, opened and had its fields. None asked whether
we understood it: a mark that the reader does not know gives no error.

**What.** Each run of `eu_cellar` compares every text with its file a second time, with a reader that
shares no code with the first one ([health §9](../docs/health.md#9-does-our-text-say-the-same-as-the-file)).

**Decisions**

- **A text that differs is published, with an alert** (the owner, 31 December). Keeping it back would
  hide good texts each time that the check itself is wrong. To be looked at again after about four weeks.
- **A table, `text_check`, and no list in the run's row.** That a text still differs is a fact about the
  document, and stays one over many runs. The daily run, the alert, the email and the command read the same
  rows. Rows are written while the run goes, so 30,000 differences need no limit.
- **Only a comparison of the live text settles a row, or a person.** So a newer file that was held, or
  could not be compared, settles nothing, and no rule has to say so.
- **A person's word counts for one file, one text of ours and the same differences.** The row keeps a hash of
  both texts, so a word about the old text says nothing of a corrected one. A comparison that fails finds no
  difference, so it leaves the word as it is.
- **The comparison goes in order, article by article.** The first version counted the letters of a whole document
  and followed only lines that stand in one place. A figure turned round, a lost minus or a short line could
  hide in it. Now the letters, figures and signs of each article, recital, annex and note must follow each
  other as in the file. What cannot be placed is a difference. Each rule for how our text writes something
  (a mark of a list, a formula, a title shown as heading) has a test.
- **Measured with damage made on purpose:** 90 kinds, such as a lost line, two figures turned round and a
  deleted passage shown, in 150 stored files. At least 99 of 100 of each kind are found, except for 9 kinds that
  health §9 names (a lost bracket or quotation mark, two lines joined, a cell with only a sign, and the like).
- **More signs count since 1 January 2027.** The third review took away signs that nobody missed: the dash in
  "1440 − t", a sum, an infinity, a box to tick. They count now, and health §9 lists each one (a test compares the
  list with the code). A heading that the file does not have is a difference too, also when the text begins with it.
- **No false alarm in 179,082 stored files.** Five differ: one act of 1987 whose annexes the ZIP puts in another order,
  and the four languages of 2014/202/EU, whose ZIPs name two annexes that they do not hold (`absent_file`).
- **A file whose title and identifier disagree raises no alarm.** We show the number of the identifier, and
  the comparison takes it as the file's. Such files are counted and listed (`contradicts`). An annex or recital
  that our own rule gives another number than its title is counted apart (`other_number`): 905 of 12,262
  files, which would bury the 47 that contradict themselves.
- **The line of a deleted article is compared too.** The second review found that it was not. The comparison now
  works out from the file which act took the last piece, and compares the line, its language and its place.
- **Numbers and paths are compared whole.** Before, `art_5` passed for `art_50`.
- **"Resolved" needs proof.** The figures count what is open over all published runs, so a day without
  documents ends no alert, and a figure that is away leaves the alert as it was (`KeepLast`). A text whose comparison fails can be settled by a person who compared it by hand.
- **A file above 128 MiB is not compared, and its size is looked at before it is loaded.** With a file at
  that limit the comparison needed 523 MB at most, in a container of 1 GB like the worker's.
- **A sign that we show by its name is counted apart.** Where a formula has a sign that the reader does not know,
  we show `[IE]` or another name. The comparison takes such a name out of our text only when that sign stands in a
  formula of the file, and it knows no list of them: a new name raises no false alarm.
- **An unknown name is no difference.** The lists of names were made from 179,298 stored files.

**What it cannot see** is in [health §9](../docs/health.md#9-does-our-text-say-the-same-as-the-file).

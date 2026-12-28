# 28 December 2026: formulas in one line (W60)

## What was wrong

The check of W57 counted letters and figures. Signs were still missing:

- **Formulas:** Formex writes `=` and `+` as codes, and a fraction, an index and a root as
  elements. The reader showed only the letters, one per line: `L`, `motor`, `max`. 1,578 of
  the stored files changed when this was fixed.
- **A quotation mark in front of a point's number** (`‘9.`) was dropped: 20,155 files.
- **Words in an article's label** (`Article 9A (renumbered as Article 10)`): 22 files.

## What was decided

- **One line that keeps the order of calculation.** Brackets go around a part of a fraction
  with more than one term, around an exponent such as `10^(n + 1)`, and around a whole
  fraction with something right beside it.
- **`_` and `^` inside formulas only.** They are text anywhere else.
- **Unknown means shown, never guessed.** An element the reader does not know keeps its
  text and shows its name (`[IE]`), and the log says so. 29 places in 21,950 formulas.
- **A label's words go in front of the article's heading.** The number and the path stay. An
  article without any text is still no provision; the words in its label go to `txt`.
- **Text between two articles** is read as a sentence, so a formula or a word in bold in it
  does not break the line.

## How it was checked

- The stored files hold 56 kinds of element and code in formulas. One, `IE`, has no meaning
  the reader knows.
- A test makes 4,000 random formulas, writes each as a line, calculates the line and compares
  it with the value of the formula. It covers signs, brackets, fractions, powers and roots.
- All 161,774 stored Formex files were compared with the live reader: 21,377 differ, and no
  path or number changed. Every letter, sign and quotation mark was counted again.
- The largest formula has 129 elements, the deepest 13 levels: 0.15 ms at most. 100,000
  fractions in a row take 0.4 seconds, so the time follows the size.
- The security review of the commit found that the reader asked at every level again whether
  an article stands further in: 10 seconds for a made-up file that is 200 levels deep. Every
  answer is now kept, and that file takes 0.5 seconds.

## For the next reader

- A quotation mark in front of an article's own label is still lost (17 files).
- Published documents keep the old text until W59 reads them again. The quotation mark alone
  touches about 16,600 of them; whether they are corrected for that is the owner's decision.

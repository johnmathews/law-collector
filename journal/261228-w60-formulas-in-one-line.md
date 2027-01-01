# 28 December 2026: formulas in one line (W60)

## What was wrong

The check of W57 counted letters and figures. Signs were still missing:

- **Formulas:** Formex writes `=` and `+` as codes, and a fraction, an index and a root as
  elements. The reader showed only the letters, one per line: `L`, `motor`, `max`. 2,454 of
  the stored files changed when this was fixed.
- **A quotation mark in front of a point's number** (`‘9.`) was dropped: 21,891 files.
- **Words in an article's label** (`Article 9A (renumbered as Article 10)`): 26 files.

## What was decided

- **One line that keeps the order of calculation.** Brackets go around a part of a fraction
  with more than one term, around an exponent such as `10^(n + 1)`, and around a whole
  fraction with something right beside it.
- **`_` and `^` inside formulas only.** They are text anywhere else.
- **Unknown means shown, never guessed.** An element the reader does not know keeps its
  text and shows its name (`[IE]`), and the log says so: 79 places in
  some 35,000 formulas.
- **A label's words go in front of the article's heading.** The number and the path stay. An
  article without any text is still no provision; the words in its label go to `txt`.
- **Text between two articles** is read as a sentence, so a formula or a word in bold in it
  does not break the line.

## How it was checked

- The stored files hold 56 kinds of element and code in formulas. One, `IE`, has no meaning
  the reader knows.
- Tests make 4,000 random formulas, 3,000 sides of equations and 2,000 sentences with formulas
  in them. Each is written as a line, the line is calculated, and the result must be the value
  of the formula. Another test puts elements in any order and finds every word back once.
- 179,294 of the 179,322 stored Formex files were compared with the live reader; the other 28 are
  too large for the script. 23,868 differ, and no path or number changed. Every letter, sign and
  quotation mark was counted again.
- The largest formula has 129 elements, the deepest 13 levels: 0.18 ms at most. 100,000
  fractions in a row take 0.5 seconds, so the time follows the size.
- The security review of the commit found that the reader asked at every level again whether
  an article stands further in: 10 seconds for a made-up file that is 200 levels deep. Every
  answer is now kept, and that file takes 0.5 seconds.

## What the review found

The first version was right inside a formula and wrong at its edges. Its random test could not
see that, because it only made formulas that stand alone:

- **Text beside a formula:** `follows:a = bwhere`, and `a / b(1 + r)` for a fraction times
  `(1 + r)`. The reader now looks at what stands in front of a formula and behind it.
- **A bar as a bracket:** `|c|` and then `−a / b` read as a subtraction. 8 stored files have a
  bar beside a fraction.
- **A comparison beside an older fraction bar:** `(L = 10) / t` for `L = 10 / t`, in 4 files.
- **Forms that no stored file has:** a mixed number inside a formula, a root in front of a
  fraction, loose text in a fraction.
- **Numbers of articles:** `5a`, `3 bis` and `10.17` in front of a title. All distinct labels of
  the stored files were read again; one version made headings of `2ab`, another of
  `98 tot en met 110`.

The next round found five more, again where things meet:

- **A number was lost without a log line.** `100` in front of a fraction that itself starts with
  a fraction of figures became nothing. The random test compared values and never made this
  shape. It makes it now, and it also compares every figure of the formula with the line.
- **A displayed formula that ends in a word** was glued to the next one: `m = 5 kgwhere m`.
- **A slash with a space behind it** in front of a formula: `y / a / b` for `y / (a / b)`.
- **The formula's own brackets** went: `5 1/2` for `5(1/2)`.
- **Words under a fraction bar** were taken for a word that goes on: `r / (own funds)a` for
  `(r / (own funds)) a`. Found with the reviewer's random sentences.

Two lessons:

- **"All stored files" was not all.** The list held the files of published texts and those of one
  run. 17,552 files that were collected and never published were missing. They were read too, for
  W57 as well: the live reader refuses none that the reader before it read.
- **A fault that came back three times needed a test for every element.** A level that reads all
  that is inside it makes a deep file slow. A test now counts the function calls for each element
  that can hold itself, with nine kinds of text beside it. The first try missed the known fault,
  as it put nothing beside the element, so it was first proven on the old code.

## For the next reader

- A quotation mark in front of an article's own label is still lost (21 files).
- Published documents keep the old text until W59 reads them again. The quotation mark alone
  touches about 16,600 of them; whether they are corrected for that is the owner's decision.

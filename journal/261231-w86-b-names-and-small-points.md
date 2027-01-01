# W86-b: ZIPs whose inner names are wrong, and small points of the EU reader

**Date:** 2026-12-31, and 2027-01-01 for the second reading

## What was done

- A Formex ZIP whose names are on the wrong files is now read when an annex in it includes other
  files. Until now the reader refused it.
- A change in a deletion, by an act that the file does not list, is a remark.
- A mark that is too long is refused with that reason.
- A function sign with empty limits is `f`, as one without limits was.
- The second reading (W88) follows both, by rules of its own. It also finds more: a dash that is lost
  behind a figure at the end of a line, a heading made of another number in the article's title, a sign
  that is lost in a heading or in the words of a title, and an annex whose parts do not stand in the order
  of their numbers.

## Decisions

- **The numbers inside the files decide, and nothing else.** Each file states its own number, and
  what an annex includes has the annex's number and one more place. The names of these ZIPs hold the
  page of the Official Journal, which the reader does not use. In the files that we hold, the pages
  follow the order that the numbers give: 92 of 92.
- **The second reading uses the numbers only when the names cannot be right:** an annex names a file that
  is no part of it, and for each file that it names there is one with the next number. Very few
  ZIPs are like that. In 244 of the 166,972 ZIPs of acts that we hold the names are right and the numbers
  do not go 1, 2, 3, so the numbers alone would not do.
- **A name that is on no file of the ZIP says that the file is not there.** Then the numbers are not used:
  the next number can be that of an appendix that the sheet lists, which would land in the place of the
  absent file. With wrong names the reader refuses such a ZIP; the second reading names the absent file.
- **With wrong names, a text that the sheet lists is never the included one.** This holds only then: with
  right names 24 annexes and 13 acts that we hold include a file with the number of a listed one.
- **A member of a ZIP is a text only when it begins as XML**, after a byte order mark and white space, as in
  the reader. The second reading looked for a tag anywhere in the first 4,096 bytes, and a JPEG picture can have
  `<Z` there by chance. Six pictures in the French text of 22006A1229(04) do, and the comparison failed on
  them. The text was right.
- **An annex whose parts fall in number gets an alarm.** The names still decide, but two of them can have
  changed places. One of the 11,970 annexes with included files that we hold is so.
- **An act that includes files under wrong names stays refused.** Its next numbers are its annexes,
  so nothing says which file it includes.
- **A text that nothing lists or includes is refused, whatever its name.** Leaving it out would hide
  a part of the law.

## What the second reading still does not see

- Two annexes that the sheet lists, each under the other's name, when the files do not state their numbers.
- A hyphen that is a minus right behind the number in an article's title.
- A dash or minus that moves over the end of a line or cell.
- A sign in the heading of an annex that has no title of its own.

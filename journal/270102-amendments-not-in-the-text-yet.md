# Amendments that are not in a law's text yet

A source can know of an amendment long before it works it into the text. Publishing now stores these lists and the API shows
them. No source of today declares one: the reader of the first one that does is the next step.

**Decisions**

- **The list belongs to the law in one language, and the newest file decides.** A source gives the list of today in the file of
  every version, old ones too. So `effect_list` remembers which file the stored list is from, also when that list is empty.
- **The list is written before the text is looked at.** A document whose text is older, unchanged or history can still have the
  newest list.
- **None and an empty list differ.** None says nothing. An empty list clears the stored one.
- **No event.** The law does not change when a source notes an amendment. The change of the text is the news.
- **A correction may write a list,** because it is the command that mends one which was read wrong. Only of the file that the list
  is from, or from the newest file when the law has no list. And never over what a later run wrote: without that rule, two
  corrections released in the wrong order brought the wrong list back.
- **The API shows three and the number,** and all of them only for the law itself. One law has 1,493.
- **The number is counted, not stored.** An index in the order of the answer holds all that the count needs. A page of 100 laws
  with 1,500 amendments each takes 19 ms, against 77 ms without that index.
- **Each amendment has its `language` in the answer.** The versions of a law without `lang` show several languages at once.

**Found on the way:** a list of rows that goes to the driver as `executemany` is one statement for each row, and the events of
SQLAlchemy show only one. The test that counts statements counts the rows too.

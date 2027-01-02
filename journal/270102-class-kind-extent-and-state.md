# Law, rules and guidance told apart: the data and publishing

The sources to come mix law with rules and guidance, and some publish only the text of today. The design is
in `docs/specs/270101-law-rules-and-guidance.md`. This is its first half: what is stored and how it is published.
The API follows.

**Decisions**

- **The class has no column.** It follows from the type, and for two mixed types from a label, both in
  `source.toml`. So a change of the setting needs no rewrite of 177,000 works. `class_of` (Python) and
  `has_class` (SQL) say the same, and a test compares them.
- **A source that gives only its current text** has versions that start on the day we first read them. A text that comes
  back is a new version with the id `X~2`, so that a client sees it again, with its difference from the one between.
- **A mark of the source** ("no longer current") is an event of its own, `state_changed`. Not for a first version,
  history, a correction, or the same file read better. It counts for the rule that holds a run with many changes.
- **The checks on the new columns stay `NOT VALID`.** They hold for each new row, and every old row passes them by
  being empty. Validating would read 15 million rows while nobody else can.
- **The migration gives way, never a request.** It asks for all its locks at once, an eighth of a second for each,
  and tries again. Half a second as `lock_timeout` was wrong: it counts for each table, and a reader waited 1.26 seconds.
- **Each migration has a transaction of its own.** In one for all, a migration before this one kept its locks for
  the minutes in which this one tried.

**Found on the way:** a correction kept every published field by its name, and broke on a field without a column.

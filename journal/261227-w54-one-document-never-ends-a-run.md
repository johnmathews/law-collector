# One document never ends a run (W54)

2026-12-27. Run 44, the backfill of about 59,000 consolidated EU texts, stopped after 1,345
documents.

## What happened

The French text of Directive 2005/36/EC has a closing quotation mark written as
`CODE="00"`. Our reader turned the code into the character it names, a NUL. Postgres does
not store a NUL, and an error while staging a document ended the run. No text of the law was
lost in the file: only the style of one closing mark.

## Decisions

- **The reader** writes `"` for a code that names no character XML allows. No published
  provision held such a character (4 million checked), so no published text changes.
- **A document the database refuses is one failed document.** The SQLSTATE decides, because
  SQLAlchemy uses one exception class for a lost connection and for an exceeded limit.
- **What the publish could not store fails while collecting.** Three faults passed the
  collecting and then quarantined the whole run. The full-text index is the real risk: it
  holds 1 MB, and run 44 already had a provision at 0.69 MB.
- **A failed run can be reused.** `--reuse-run` refused every run with a verdict, and a failed
  run always has one. So an error on the second day would have cost both days. That includes
  a `blocked` one, after the owner's yes; its rows last 3 days.
- **A refused withdrawal still ends the run.** Counting it as a failure would publish the run
  and leave a withdrawn text public.
- **At most 5,000 provisions.** The review expected the publish to fail at about 32,000, the
  limit on parameters. Trying it showed that Postgres runs out of stack at about 7,250 pairs
  in one `IN`.
- **The reason holds no text of the document.** Postgres quotes the row in its CONTEXT, and
  SQLAlchemy adds the values. Gazette notices name private people.
- **A lost database connection stops the run during a download too.** Before, each document
  counted as a failed download, and the run went through the rest of its list.

## Still open

- A provision over the index's limit is missing from the collection, and counted. Indexing it
  in parts would need a change of the schema.
- The publish could look provisions up in batches, and take a document of any number.
- When the store for raw files is down, every document still counts as a failed download.

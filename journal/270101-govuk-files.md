# The files of GOV.UK documents

On GOV.UK, 60% of the statutory guidance and 92% of the "regulation" documents have only a short summary as text. The rest is in a
PDF or Word file on another host. The owner wanted those files as soon as possible, so `uk_govuk` now copies them (W6b). The rules,
the table of good and bad answers, the costs and the commands are in `docs/sources/uk-govuk.md` §5 to §7.

## Decisions

- **`files_of` in `source.toml` names the types:** statutory guidance and regulations to begin with. Another type is one line. It is a field
  of its own beside `[document_types]`, because that one holds a number for each type. Any source can use it.
- **The files come right after their document,** in the way of its attached pages. So a restart loses none: the answer that is taken over
  names them again.
- **A route `files` gets all of them in one go.** The first copy of the pages probably runs before this is live, and the daily runs would take
  30 days or more. The route asks about 8,800 addresses and not 119,000. It changes nothing in the daily copies, and a later reading
  asks the same, as the row of a copy names its route. The price is one command by hand for each type that is added, and a run that always says
  that it is not complete.
- **A dead file is an answer, and many are a gap,** as for documents. A file of another size than its document says is kept and counted:
  an error would keep every copy incomplete, and leaving it out would lose it.
- **Trouble with the file server costs no document.** A refusal, or silence, normally ends a run. Here the run goes on without files and the copy is not
  complete, because a day without the documents is lost for good.
- **At most 128 MiB for a file.** The worker has 1 GB, and a run can need three times the size of a file for a moment.
- **The row of a copy keeps `files_of`.** Without that, a reading of the copies made before today would ask for thousands of files
  that they do not have.

## Open

- Nobody has asked the file server faster than once in two seconds. The owner approved 600 requests a minute, one at a time.

# GOV.UK: old files without a type

The first copy of GOV.UK (run 84, 2 January 2027) logged 26 attachments "of the unknown type None", all in
three CMA cases of 2015. That is over the limit of 20, so the copy was about to call itself incomplete.

One request for the British Gas case showed 19 entries, each with `content_type: application/pdf` and no
`attachment_type`. They are files and no pages, so no text was missing.

**Decision:** an attachment without a type is a file when its format is given and is not a web page. Without a
format, or with a web page's, it stays unknown and counts. The limit of 20 stays as it is: it found this.

**Also found:** going on from run 84 with `--reuse-run 84` gets the files of statutory guidance and regulations
as well, since every document that is taken over names its files again. So that one command replaces the run
with `--route files`. A test shows it.

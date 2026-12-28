# 2026-12-28: a too large download no longer fills the memory (W63)

**What happened:** one EU act (32024R1679) is larger than the 512 MiB limit. The fetch layer read it
into memory up to the limit and refused it then, once per language. That brought the running backfill
to 950 of its 1,024 MB.

**What changed** ([fetch layer §3.2](../docs/fetch-layer.md#32-large-bodies)):

- A size stated over the limit is refused before the body is read.
- A body above 32 MiB goes to a temporary file while it is read, and is counted there.
- An accepted body is held once. Before, it was copied, so 500 MiB needed over 1 GiB.

**Choices:**

- **A nameless temporary file** (`tempfile.SpooledTemporaryFile`), so there is nothing to clean up
  after a killed process.
- **A full disk is not retried.** Another try would download the same file and fill the disk again.
- **A 304 is not judged by its `Content-Length`:** it states the size of the document it does not
  send.
- **The limit stays 512 MiB.** An accepted document still needs its own size in memory. A lower limit
  for one host is a line in its `source.toml`.

**Not known:** whether CELLAR states the size of these files. Both cases are covered, so nobody has
to ask the portal.

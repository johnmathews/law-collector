# The machine dashboard is live

#120 was merged on 29 December at 23:57 CET. The new image ran on the home server from 23:59, and the page
was loaded into Grafana just after midnight, with the link on "law-collector health".

**Checked live.** Every query of the page returns data. Sizes and free space agree with `df` on the VM.

**Corrected.** The page says 43 GB used on the database's disk, and `df` says 36. The difference is the 5%
that ext4 keeps for root, which Postgres cannot use. The sum stays, because the alerts and the 80% line count
the same way; the panel now says so.

**Seen on the first day, not looked into.** Of the 35 GB in the database, `staged_item` holds 14 GB, as much
as all the published article texts (`provision_version`, 13.8 GB).

**What is deliberately not done.** `test_password_hashing_runs_at_most_the_configured_number_at_once` failed
once on a busy machine and passes alone: #121.

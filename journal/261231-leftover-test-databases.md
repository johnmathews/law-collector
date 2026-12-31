# Leftover test databases

The local Postgres held 537 `lawc_test_*` databases that no test run used, about 5 GB. The fixtures drop what
they make when they end, but a test run that is killed never gets there. The owner had the databases removed
and asked for a fix.

## What was decided

- **Each test run first drops what earlier runs left behind,** before it makes its template database
  (`tests/db/conftest.py`). Nobody has to remember a clean-up command.
- **A database is a leftover when two things are true:** the process whose id is in its name has ended, and it
  is more than two hours old. The process alone is not enough: tests in a container use the same Postgres, and
  their process ids mean nothing on the host.
- **No drop is forced.** Postgres refuses to drop a database that is in use, and the next run tries again.
- **No lock between test processes.** Several may clean up at once. A drop that another process did first fails,
  and the clean-up goes on.

So a killed run's databases stay for two hours at least, until the next test run after that.

## How it was checked

A real test run was killed with `kill -9` and left its databases. The next run kept them, because they were
young. With their files set to three hours old, the run after that dropped them.

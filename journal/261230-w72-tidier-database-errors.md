# W72: tidier database errors for the account tables

An error of a statement on `account`, on a table that links to it, or on `login_attempt` now has
one short form: the statement, the constraint or cause, and the SQLSTATE. The errors of every other
table stay as they were.

- **One place.** `create_engine` (`lawc.db.session`) listens to SQLAlchemy's `handle_error`, so every
  process and command has it, and a new statement on these tables gets it without extra code.
- **The list cannot fall behind.** `SUBSCRIBER_TABLES` names the tables, and a test reads the whole
  schema: a new table that links to an account must be in it.
- **A statement that names no table** says in a comment which one it belongs to: the sign-in lock.

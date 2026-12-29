# W72: tidier database errors for the account tables

An error of a statement on an account table (`account`, `account_session`, `login_attempt`,
`api_key`) now has one short form: the statement, the constraint
or cause, and the SQLSTATE. The errors of every other table stay as they were.

- **One place.** `create_engine` (`lawc.db.session`) listens to SQLAlchemy's `handle_error`, so every
  process and command has it, and a new statement on these tables gets it without extra code.
- **A statement that names no table** says in a comment which one it belongs to: the sign-in lock.

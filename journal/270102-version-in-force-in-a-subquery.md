# The version in force, inside another query

`holds_on` says in SQL which version of a law is in force on a date, for many laws at once. The date can be
"today in the law's own country", which reads the table `work`. Used two queries deep, SQL did not take the
row of the query around it but every work in the table. So around midnight one country's day counted for
the laws of another: with a Dutch law already on the next day, a law on UTC had no version in force.

Search is the only place that uses the rule today, one query deep, where it was always right. The SQL of 16
kinds of search is the same, letter for letter, before and after. The new filters of `GET /v1/works` (kind,
extent, state) use it deeper, and a test of those found it.

**Decision:** the rule names the tables that it takes from the query around it, so that it can be used at any depth.

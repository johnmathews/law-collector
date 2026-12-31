"""The daily email to the owner: what went wrong in a day, and whether it is resolved (W89).

`collect` reads the database and `grafana` the alerts, into the `Facts` of `facts`. `problems`
makes one list of problems of them, `view` the email's content, `render` its HTML and its text.
`send` hands it to the mail service, and `jobs` does all of it once a day (docs/daily-email.md).
"""

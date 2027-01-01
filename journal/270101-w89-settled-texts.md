# W89: the daily email sees at once that a text is settled

A preview of the email asked the owner to look at a text that had been settled seconds before. The line follows a
Grafana alert, and that alert fires while the highest figure of the last ten minutes is above 0. So it stops up to
about twelve minutes after the work is done.

The two alerts about compared texts now also ask the tables. The worker's metric and the email use one function for
the figure (`open_text_figures`), so they cannot count differently. That matters for findings that a run could not
save: they have no row in `text_check`, and still count.

**It works in both directions.** With a figure above 0 and no alert yet, the email says what the alert is about to
say. The other way around would be a day's email that is silent about a fault that the tables know.

**When Grafana is silent the figure adds nothing.** The email says then that alerts are missing. A line with the time
of the email as its start would be wrong for a text that is open for days.

The alert itself stays as it is.

## The overview says what went well too

On the same preview the line "EU law" had only the problem, and not that the day's collection was published. The
owner chose "Published 07:47. 1 thing needs you" on 1 January. The problem itself is told in full below the board.
When the daily run was not published, the line still names the oldest problem.

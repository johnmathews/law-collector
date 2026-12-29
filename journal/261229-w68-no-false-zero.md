# W68: a rate that nobody recorded is not 0

John saw the pace of publications.europa.eu at 0 while a backfill was collecting from it, and asked why.
Run 51 started on 28 December on an image from before W61, which does not record its requests.
`lawc_fetch_host_reached` is then 0, and the page drew that as a rate.

**Decision.** The rate is an average over five-minute slots that had requests, so 0 never is a rate. The
page says "none recorded" in the table, on the page of the source and in the graph's legend, and draws
no line. The help texts name the two causes: nobody asked, or a run on an older version did.

**Not done.** A line with the documents a minute of such a run (18.8 for run 51, against 19 files a
minute in its log). It needs a join with the runs that are going on, for one run that ends tomorrow.
The metric itself is unchanged: 0 when nothing was recorded, as its help says.

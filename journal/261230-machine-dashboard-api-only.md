# The request graphs read the API's counters only

#126 made every request counter start at 0 and let an API that is down show as a gap. The gap did not come:
the worker's process has the same counters, always 0, so the sum was 0 without the API. Seen in Prometheus
right after the deploy (16 series from each role). The queries now ask for `role="api"`, and a test checks it.

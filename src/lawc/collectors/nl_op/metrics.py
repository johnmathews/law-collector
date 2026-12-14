"""nl_op's Prometheus metric: items discovery skipped (lane a's `lawc_collector_` prefix)."""

from prometheus_client import Counter

SKIPPED = Counter(
    "lawc_collector_skipped_items",
    "Publications a collector's discovery skipped, counted once per discovery.",
    ["source", "reason", "collection"],
)

"""Prometheus metrics shared by the collectors (lane a's `lawc_collector_` prefix).

`SKIPPED` counts the items a collector's discovery saw and left out (out-of-scope
collections or classes, items without text), once per discovery. W8 introduced it for
nl_op; eu_cellar counts into it too. Its name and labels are what dashboards read.
"""

from prometheus_client import Counter

SKIPPED = Counter(
    "lawc_collector_skipped_items",
    "Items a collector's discovery skipped, counted once per discovery.",
    ["source", "reason", "collection"],
)

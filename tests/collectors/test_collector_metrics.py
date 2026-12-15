"""The shared skipped-items counter (`lawc.collectors.metrics`), used by nl_op and eu_cellar.

W8 introduced `lawc_collector_skipped_items_total` in `nl_op/metrics.py`; W9 counts its
skips in it too, so it moved to `lawc.collectors.metrics`. W8's tests and dashboards read
the metric by name and labels, so these pins keep both, and keep nl_op's import working.
"""

from prometheus_client import REGISTRY

from lawc.collectors import metrics
from lawc.collectors.nl_op import metrics as nl_op_metrics

NAME = "lawc_collector_skipped_items_total"


def test_pin_the_counter_keeps_its_name_and_labels() -> None:
    labels = {"source": "pin_source", "reason": "pin_reason", "collection": "pin"}
    metrics.SKIPPED.labels(**labels).inc(2)
    assert REGISTRY.get_sample_value(NAME, labels) == 2.0
    assert metrics.SKIPPED._labelnames == ("source", "reason", "collection")


def test_nl_op_counts_into_the_shared_counter() -> None:
    assert nl_op_metrics.SKIPPED is metrics.SKIPPED

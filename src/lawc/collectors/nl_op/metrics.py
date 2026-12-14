"""nl_op's Prometheus metric: the shared skipped-items counter, re-exported.

The counter lives in `lawc.collectors.metrics` since eu_cellar counts its skips too.
"""

from lawc.collectors.metrics import SKIPPED

__all__ = ["SKIPPED"]

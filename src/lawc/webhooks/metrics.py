"""The webhook metrics (docs/webhooks.md §7). No label carries a URL, a key or an id."""

from prometheus_client import Counter

DELIVERIES_CREATED = Counter(
    "lawc_webhook_deliveries_created",
    "Webhook deliveries the dispatcher wrote: one per matching watch and change event.",
)
ATTEMPTS = Counter(
    "lawc_webhook_attempts",
    "Webhook requests: succeeded (2xx), failed, or refused by the address guard.",
    ["outcome"],
)
ATTEMPTS_HELD = Counter(
    "lawc_webhook_attempts_held",
    "Delivery jobs that sent nothing: busy (the watch had a request in flight) or paused "
    "(the watch's breaker is open).",
    ["reason"],
)
WATCHES_PAUSED = Counter(
    "lawc_webhook_watches_paused",
    "Times a watch's breaker paused it after consecutive failed requests.",
)
DELIVERIES_FINISHED = Counter(
    "lawc_webhook_deliveries_finished",
    "Webhook deliveries that ended: succeeded, failed (out of attempts, or 410) or cancelled.",
    ["status"],
)
WATCHES_DISABLED = Counter(
    "lawc_webhook_watches_disabled",
    "Watches disabled: gone (the receiver answered 410) or failing (about 3 days of failures).",
    ["reason"],
)

"""Verify a law-collector webhook delivery (Standard Webhooks `v2a`, ed25519).

The webhooks guide (`docs-site/docs/webhooks.md`) shows this file's two marked parts.
Run it to check the verifier against the Standard Webhooks spec's worked example, the
vector law-collector's own signer is tested with:

    pip install 'standardwebhooks[asymmetric]'
    python verify_webhook.py

CI runs it too (`tests/api/test_api_guides.py`), so the sample cannot go stale.
"""

# The second part imports what only the check needs, so the guide's first part stays short.
# ruff: noqa: E402

# --8<-- [start:verify]
from collections.abc import Mapping
from typing import Any

from standardwebhooks import WebhookAsymmetric


def verify_delivery(
    raw_body: bytes, headers: Mapping[str, str], *, endpoint_id: str, public_key: str
) -> Any:
    """The delivery's JSON body, once its signature checks out.

    `raw_body` is the request body exactly as received, before any JSON parsing.
    `endpoint_id` and `public_key` come from your watch (`POST /v1/watches` returned
    them), never from the request. Raises `WebhookVerificationError` when the signature
    does not match, or when `webhook-timestamp` is more than five minutes from now.
    """
    verifier = WebhookAsymmetric(endpoint_id, [public_key])
    return verifier.verify(raw_body, dict(headers))


# --8<-- [end:verify]

# --8<-- [start:check]
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
from unittest import mock

from standardwebhooks.webhooks import WebhookVerificationError


@dataclass(frozen=True)
class Example:
    endpoint_id: str
    public_key: str
    headers: dict[str, str]
    body: bytes


# The worked example of the Standard Webhooks spec (1.0.0, "Asymmetric signatures").
SPEC_EXAMPLE = Example(
    endpoint_id="ep_2fVZdC8Kx9TR4ZoCqHWt3NnLgRb",
    public_key="whpk_uWKK13PfwqyOgrqT0OrWKcS2uVD7e89+oUKnkoPjx7w=",
    headers={
        "webhook-id": "msg_2KWPBgLlAfxdpx2AI54pPJ85f4W",
        "webhook-timestamp": "1674087231",
        "webhook-signature": "v2a,kG9XaxZjAEpKB8KeQQb5G1Xp73YH5Rf5gxoWe7cg1kYMiyspdtZXe9w+"
        "dAwKeOurAwxfqmlOG/QR4m9s37DzAg==",
    },
    body=b'{"type":"contact.created","timestamp":"2022-11-03T20:26:10.344522Z",'
    b'"data":{"id":"1f81eb52-5198-4599-803e-771906343485"}}',
)


def at_the_examples_time[T](check: Callable[[], T]) -> T:
    """Run `check` with the library's clock at the example's timestamp (January 2023).

    The library refuses a delivery more than five minutes old, so the example verifies
    only at its own time. Never do this with real deliveries.
    """
    sent = int(SPEC_EXAMPLE.headers["webhook-timestamp"])

    class ExampleTime(datetime):
        @classmethod
        def now(cls, tz: tzinfo | None = None) -> "ExampleTime":
            return cls.fromtimestamp(sent, tz=tz or UTC)

    with mock.patch("standardwebhooks.webhooks.datetime", ExampleTime):
        return check()


def check_spec_example() -> Any:
    """The example's body, verified with the example's endpoint id and public key."""
    example = SPEC_EXAMPLE
    return at_the_examples_time(
        lambda: verify_delivery(
            example.body,
            example.headers,
            endpoint_id=example.endpoint_id,
            public_key=example.public_key,
        )
    )


def main() -> int:
    event = check_spec_example()
    print(f"verified {event['type']}")
    try:
        at_the_examples_time(
            lambda: verify_delivery(
                SPEC_EXAMPLE.body,
                SPEC_EXAMPLE.headers,
                endpoint_id="ep_another_watch",
                public_key=SPEC_EXAMPLE.public_key,
            )
        )
    except WebhookVerificationError:
        print("refused for another endpoint id")
        return 0
    print("ERROR: a delivery for one endpoint verified for another", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
# --8<-- [end:check]

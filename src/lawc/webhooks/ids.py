"""Ids law-collector chooses for webhooks: endpoint ids and message (`webhook-id`) ids.

Each is a prefix and 26 characters of lowercase base32 (128 random bits from `secrets`):
no `.`, which the spec forbids in both because they are joined with dots when signed,
and nothing a client controls.
"""

import base64
import secrets

ENDPOINT_PREFIX = "ep_"
MESSAGE_PREFIX = "msg_"


def _token() -> str:
    return base64.b32encode(secrets.token_bytes(16)).decode("ascii").rstrip("=").lower()


def new_endpoint_id() -> str:
    """A watch's endpoint id: unique, fixed for the watch's life."""
    return ENDPOINT_PREFIX + _token()


def new_message_id() -> str:
    """A delivery's `webhook-id`: the same on every attempt."""
    return MESSAGE_PREFIX + _token()

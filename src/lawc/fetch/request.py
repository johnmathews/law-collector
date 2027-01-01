"""The name that a request's stored state goes under (docs/fetch-layer.md §2.1)."""

import json
from collections.abc import Mapping

import httpx2

from lawc.blobstore import sha256_hex

NEGOTIATED = ("accept", "accept-language")
"""The request headers that choose between the forms that one address has of a document."""


def json_body(body: object) -> bytes:
    """`body` as a POST sends it: JSON with sorted keys and no spaces, so that two bodies that
    say the same are the same bytes. ValueError or TypeError for what JSON cannot hold."""
    # JSON makes text of a key that is a number, and texts sort in another order than numbers.
    as_sent = json.loads(json.dumps(body, allow_nan=False))
    return json.dumps(as_sent, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def variant_of(sent: Mapping[str, str], usual: Mapping[str, str]) -> str:
    """The form of a document that a request with the headers `sent` asks for, as
    `accept=text/html`, or "" when it is the one that the host's `usual` headers ask for."""
    asks, default = httpx2.Headers(sent), httpx2.Headers(usual)
    return " ".join(
        f"{name}={asks[name]}"
        for name in NEGOTIATED
        if name in asks and asks[name] != default.get(name)
    )


def request_key(url: str, body: object = None) -> str:
    """What `fetch_state.url` holds for a request.

    For a GET (no `body`) that is the address. For a POST it is `POST <address> sha256:<hash>`,
    with the hash of the body as it is sent. That is no address, so code that takes the column
    for one to ask fails before it asks anything.
    """
    if body is None:
        return url
    return f"POST {httpx2.URL(url)} sha256:{sha256_hex(json_body(body))}"

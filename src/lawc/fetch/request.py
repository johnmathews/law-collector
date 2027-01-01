"""The name that a request's stored state goes under (docs/fetch-layer.md §2.1)."""

import json

import httpx2

from lawc.blobstore import sha256_hex


def json_body(body: object) -> bytes:
    """`body` as a POST sends it: JSON with sorted keys and no spaces, so that two bodies that
    say the same are the same bytes. ValueError or TypeError for what JSON cannot hold."""
    text = json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return text.encode()


def request_key(url: str, body: object = None) -> str:
    """What `fetch_state.url` holds for a request.

    For a GET (no `body`) that is the address. For a POST it is `POST <address> sha256:<hash>`,
    with the hash of the body as it is sent. That is no address, so code that takes the column
    for one to ask fails before it asks anything.
    """
    if body is None:
        return url
    return f"POST {httpx2.URL(url)} sha256:{sha256_hex(json_body(body))}"

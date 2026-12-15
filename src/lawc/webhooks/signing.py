"""Standard Webhooks `v2a` signatures: ed25519 over the SHA-256 of the signed content.

    signature = base64(ed25519_sign(private_key, SHA-256("endpoint_id.msg_id.timestamp.payload")))

One key pair signs for every watch (the spec's recommendation: one per environment);
the endpoint id in the signed content keeps a delivery for one watch from verifying for
another. Keys are written as the spec serialises them: `whsk_` plus the base64 of the
32-byte ed25519 seed for the private key, `whpk_` plus the base64 of the 32-byte public
key. The private key is never returned, logged or stored in the database; only
`SigningKey.secret` (for `keygen`) holds it as text.

Signing uses `cryptography` directly; tests check the result against the spec's worked
example and the official `standardwebhooks` verifier (docs/webhooks.md §5).
"""

import base64
import binascii
import hashlib

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from lawc.config import LOCAL_WEBHOOK_SIGNING_KEY, Settings

SECRET_PREFIX = "whsk_"  # noqa: S105 (the format's prefix, not a secret)
PUBLIC_PREFIX = "whpk_"
SCHEME = "v2a"
_SEED_BYTES = 32


class SigningKeyRefusedError(RuntimeError):
    """The settings hold a key this process must not sign with (the public local key
    without LAWC_ENV=local set explicitly)."""


def signed_content(endpoint_id: str, message_id: str, timestamp: int, payload: bytes) -> bytes:
    """The SHA-256 (raw 32 bytes) of `endpoint_id.msg_id.timestamp.payload`: what is signed."""
    head = f"{endpoint_id}.{message_id}.{timestamp}.".encode()
    return hashlib.sha256(head + payload).digest()


class SigningKey:
    """An ed25519 key pair in Standard Webhooks form. Its repr shows the public key only."""

    __slots__ = ("_private", "public_key")

    def __init__(self, private: Ed25519PrivateKey) -> None:
        self._private = private
        raw = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        self.public_key = PUBLIC_PREFIX + base64.b64encode(raw).decode("ascii")

    @classmethod
    def from_secret(cls, secret: str) -> "SigningKey":
        """The key a `whsk_...` text holds; ValueError (never quoting it) when it is not one."""
        malformed = "not an ed25519 signing key: expected whsk_ and the base64 of 32 bytes"
        if not secret.startswith(SECRET_PREFIX):
            raise ValueError(malformed)
        try:
            seed = base64.b64decode(secret.removeprefix(SECRET_PREFIX), validate=True)
        except (binascii.Error, ValueError):
            raise ValueError(malformed) from None
        if len(seed) != _SEED_BYTES:
            raise ValueError(malformed)
        return cls(Ed25519PrivateKey.from_private_bytes(seed))

    @classmethod
    def generate(cls) -> "SigningKey":
        """A new random key pair."""
        return cls(Ed25519PrivateKey.generate())

    @property
    def secret(self) -> str:
        """The private key as `whsk_...`. Only `keygen` prints it; nothing else may."""
        seed = self._private.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
        return SECRET_PREFIX + base64.b64encode(seed).decode("ascii")

    def sign(self, *, endpoint_id: str, message_id: str, timestamp: int, payload: bytes) -> str:
        """The `webhook-signature` value for one request: `v2a,<base64 signature>`."""
        digest = signed_content(endpoint_id, message_id, timestamp, payload)
        return f"{SCHEME},{base64.b64encode(self._private.sign(digest)).decode('ascii')}"

    def __repr__(self) -> str:
        return f"SigningKey(public_key={self.public_key!r})"

    __str__ = __repr__


def signing_key_refusal(settings: Settings) -> str | None:
    """Why this process must not sign with its configured key, or None when it may.

    The public local key, which is also what a missing LAWC_WEBHOOK_SIGNING_KEY gives,
    is refused everywhere but a process with LAWC_ENV=local set explicitly (the demo
    credentials' rule, `Settings.demo_credentials_allowed`): a signature made with it
    proves nothing, and a deployment that forgets LAWC_ENV is not local.
    """
    if settings.webhook_signing_key.get_secret_value() != LOCAL_WEBHOOK_SIGNING_KEY:
        return None
    if settings.demo_credentials_allowed:
        return None
    return (
        "LAWC_WEBHOOK_SIGNING_KEY is missing or holds the public local-only key, which signs "
        "only where LAWC_ENV=local is set explicitly (here LAWC_ENV is "
        f"{settings.env if settings.env_declared else 'not set'}); set "
        "LAWC_WEBHOOK_SIGNING_KEY to a key made with `python -m lawc.webhooks keygen`"
    )


def signing_key_from_settings(settings: Settings) -> SigningKey:
    """The key this process signs with; SigningKeyRefusedError when it must not sign."""
    reason = signing_key_refusal(settings)
    if reason is not None:
        raise SigningKeyRefusedError(reason)
    return SigningKey.from_secret(settings.webhook_signing_key.get_secret_value())

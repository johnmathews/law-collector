"""Signing: the spec's worked example, the official verifier, the keys and their refusal."""

import base64
import subprocess
import sys
from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError
from standardwebhooks import WebhookAsymmetric, WebhookAsymmetricSigner
from standardwebhooks.webhooks import WebhookVerificationError

from lawc.config import LOCAL_WEBHOOK_SIGNING_KEY, Settings
from lawc.webhooks.signing import (
    SigningKey,
    SigningKeyRefusedError,
    signed_content,
    signing_key_from_settings,
    signing_key_refusal,
)

# The spec's worked example (Standard Webhooks 1.0.0, "Asymmetric signatures"). W16's
# webhooks guide quotes the same vector.
SPEC_SECRET_KEY = "whsk_4uKPjji/dhB8w6GW3YYDnIMYvXcdHrvH6lidTr4Z+EY="
SPEC_PUBLIC_KEY = "whpk_uWKK13PfwqyOgrqT0OrWKcS2uVD7e89+oUKnkoPjx7w="
SPEC_ENDPOINT_ID = "ep_2fVZdC8Kx9TR4ZoCqHWt3NnLgRb"
SPEC_MESSAGE_ID = "msg_2KWPBgLlAfxdpx2AI54pPJ85f4W"
SPEC_TIMESTAMP = 1674087231
SPEC_PAYLOAD = (
    b'{"type":"contact.created","timestamp":"2022-11-03T20:26:10.344522Z",'
    b'"data":{"id":"1f81eb52-5198-4599-803e-771906343485"}}'
)
SPEC_SIGNATURE = (
    "v2a,kG9XaxZjAEpKB8KeQQb5G1Xp73YH5Rf5gxoWe7cg1kYMiyspdtZXe9w+dAwKeOurAwxfqmlOG/QR4m9s37DzAg=="
)


def test_the_spec_worked_example_signs_to_the_spec_signature() -> None:
    key = SigningKey.from_secret(SPEC_SECRET_KEY)
    assert key.public_key == SPEC_PUBLIC_KEY
    signature = key.sign(
        endpoint_id=SPEC_ENDPOINT_ID,
        message_id=SPEC_MESSAGE_ID,
        timestamp=SPEC_TIMESTAMP,
        payload=SPEC_PAYLOAD,
    )
    assert signature == SPEC_SIGNATURE


def test_the_signed_content_is_the_spec_hash() -> None:
    content = signed_content(SPEC_ENDPOINT_ID, SPEC_MESSAGE_ID, SPEC_TIMESTAMP, SPEC_PAYLOAD)
    # The spec gives the SHA-256 of the content, base64.
    assert base64.b64encode(content).decode() == "YXCi5iN+rjB+iEb6bvg1XbWbVBL+r2S+as3k3n1Ih/A="


def test_the_official_library_signs_the_same_as_law_collector() -> None:
    signer = WebhookAsymmetricSigner(SPEC_SECRET_KEY)
    theirs = signer.sign(
        SPEC_ENDPOINT_ID,
        SPEC_MESSAGE_ID,
        datetime.fromtimestamp(SPEC_TIMESTAMP, tz=UTC),
        SPEC_PAYLOAD,
    )
    assert theirs == SPEC_SIGNATURE


def test_the_official_verifier_accepts_a_signature_law_collector_made_now() -> None:
    key = SigningKey.generate()
    now = int(datetime.now(UTC).timestamp())
    payload = b'{"type":"change.added","data":{"id":1}}'
    signature = key.sign(endpoint_id="ep_abc", message_id="msg_xyz", timestamp=now, payload=payload)
    headers = {
        "webhook-id": "msg_xyz",
        "webhook-timestamp": str(now),
        "webhook-signature": signature,
    }
    assert WebhookAsymmetric("ep_abc", [key.public_key]).verify(payload, headers) == {
        "type": "change.added",
        "data": {"id": 1},
    }
    # The endpoint id is part of what is signed: another endpoint's verifier refuses it.
    with pytest.raises(WebhookVerificationError):
        WebhookAsymmetric("ep_other", [key.public_key]).verify(payload, headers)
    # And so does the verifier of another key.
    with pytest.raises(WebhookVerificationError):
        WebhookAsymmetric("ep_abc", [SigningKey.generate().public_key]).verify(payload, headers)


def test_a_key_round_trips_and_never_shows_its_secret() -> None:
    key = SigningKey.generate()
    again = SigningKey.from_secret(key.secret)
    assert again.public_key == key.public_key
    assert key.secret.startswith("whsk_") and key.public_key.startswith("whpk_")
    assert key.secret not in repr(key) and key.secret not in str(key)
    assert key.public_key in repr(key)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "whsk_",
        "whpk_uWKK13PfwqyOgrqT0OrWKcS2uVD7e89+oUKnkoPjx7w=",
        "whsk_not base64!",
        "whsk_AAAA",
    ],
)
def test_a_malformed_key_is_refused(value: str) -> None:
    with pytest.raises(ValueError, match="whsk_"):
        SigningKey.from_secret(value)


def test_settings_refuse_a_malformed_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAWC_WEBHOOK_SIGNING_KEY", "whsk_AAAA")
    with pytest.raises(ValidationError, match="LAWC_WEBHOOK_SIGNING_KEY"):
        Settings(_env_file=None)


def test_the_local_key_is_the_default_and_is_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(_env_file=None, env="local")
    assert settings.webhook_signing_key.get_secret_value() == LOCAL_WEBHOOK_SIGNING_KEY
    assert LOCAL_WEBHOOK_SIGNING_KEY not in repr(settings)
    assert signing_key_refusal(settings) is None
    assert signing_key_from_settings(settings).public_key.startswith("whpk_")


@pytest.mark.parametrize(
    "values",
    [{}, {"env": "test"}],
    ids=["LAWC_ENV unset", "LAWC_ENV=test"],
)
def test_the_local_key_is_refused_unless_local_is_set_explicitly(values: dict[str, Any]) -> None:
    """A public key proves nothing: only a stack declared local may sign with it. A missing
    LAWC_ENV counts as not local, as for the demo credentials."""
    for settings in (
        Settings(_env_file=None, **values),
        Settings(_env_file=None, webhook_signing_key=LOCAL_WEBHOOK_SIGNING_KEY, **values),
    ):
        reason = signing_key_refusal(settings)
        assert reason is not None and "LAWC_WEBHOOK_SIGNING_KEY" in reason
        assert "LAWC_ENV=local" in reason
        assert LOCAL_WEBHOOK_SIGNING_KEY not in reason
        with pytest.raises(SigningKeyRefusedError, match="LAWC_WEBHOOK_SIGNING_KEY"):
            signing_key_from_settings(settings)
    real = SigningKey.generate()
    assert (
        signing_key_refusal(Settings(_env_file=None, webhook_signing_key=real.secret, **values))
        is None
    )


def _production(**values: Any) -> Settings:
    return Settings(
        _env_file=None,
        env="production",
        database_url="postgresql+psycopg://lawc:real@db:5432/lawc",
        s3_access_key_id="GKaaaaaaaaaaaaaaaaaaaaaaaa",
        s3_secret_access_key="a-real-secret",
        web_client_ip_header="CF-Connecting-IP",
        **values,
    )


def test_production_refuses_a_missing_or_local_key() -> None:
    missing = _production()
    explicit_local = _production(webhook_signing_key=LOCAL_WEBHOOK_SIGNING_KEY)
    for settings in (missing, explicit_local):
        reason = signing_key_refusal(settings)
        assert reason is not None and "LAWC_WEBHOOK_SIGNING_KEY" in reason
        assert LOCAL_WEBHOOK_SIGNING_KEY not in reason
        with pytest.raises(SigningKeyRefusedError, match="LAWC_WEBHOOK_SIGNING_KEY"):
            signing_key_from_settings(settings)

    real = SigningKey.generate()
    settings = _production(webhook_signing_key=real.secret)
    assert signing_key_refusal(settings) is None
    assert signing_key_from_settings(settings).public_key == real.public_key


def test_keygen_prints_a_working_pair() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "lawc.webhooks", "keygen"],
        capture_output=True,
        text=True,
        check=True,
    )
    lines = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
    key = SigningKey.from_secret(lines["LAWC_WEBHOOK_SIGNING_KEY"])
    assert lines["public_key"] == key.public_key


def test_the_module_without_a_command_says_how_to_use_it() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "lawc.webhooks"], capture_output=True, text=True, check=False
    )
    assert result.returncode == 2
    assert "keygen" in result.stderr

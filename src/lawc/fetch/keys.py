"""The key that a portal asks for (docs/fetch-layer.md §2.2).

`HostPolicy.bearer_setting` names the setting that holds it. This module is the only one that
reads the key from there, and what it gives out does not show it: a `PortalKey` prints as
stars, and replaces the key in any text that could bring it back.
"""

import base64
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Final, Self

from pydantic import SecretStr

from lawc.config import Settings
from lawc.fetch.errors import PortalKeyError
from lawc.fetch.policy import HostPolicy
from lawc.logging import HIDDEN, hide_in_logs

SHORTEST = 8
"""A shorter text is no key. Hiding one would also black out parts of ordinary words."""
_TOKEN = re.compile(r"[A-Za-z0-9\-._~+/]+=*")
"""RFC 6750's form of a bearer token. Any other sign would break or split the header."""


@dataclass(frozen=True, slots=True)
class PortalKey:
    """One host's key, as it is sent."""

    setting: str
    """The environment variable that holds it, for messages."""
    secret: SecretStr
    _shown: re.Pattern[str] = field(repr=False, compare=False)
    _shown_in_bytes: re.Pattern[bytes] = field(repr=False, compare=False)

    @classmethod
    def of(cls, setting: str, key: str) -> Self:
        """`key` must match `_TOKEN`."""
        # A portal can also show it percent-encoded, in a link or an address.
        form = "".join(
            sign if sign.isalnum() else f"(?:{re.escape(sign)}|%(?i:{ord(sign):02x}))"
            for sign in key
        )
        return cls(setting, SecretStr(key), re.compile(form), re.compile(form.encode()))

    @property
    def header(self) -> str:
        return f"Bearer {self.secret.get_secret_value()}"

    @property
    def ends(self) -> datetime | None:
        return key_end(self.secret.get_secret_value())

    def is_in(self, body: bytes) -> bool:
        return self._shown_in_bytes.search(body) is not None

    def hidden_in(self, text: str) -> str:
        return self._shown.sub(HIDDEN, text)

    def hidden_in_bytes(self, body: bytes) -> bytes:
        return self._shown_in_bytes.sub(HIDDEN.encode(), body)

    def hide_in_logs(self) -> None:
        hide_in_logs(self._shown)


def portal_key(host: str, setting: str, settings: Settings) -> PortalKey:
    """`host`'s key from the setting that its policy names, without the spaces and line ends
    around it. From here on this process's log hides it.

    Raises PortalKeyError when there is none, or when its text cannot be a key. The reason names
    the setting, and says nothing about the text that a reader could guess the key from."""
    variable = f"LAWC_{setting.upper()}"
    value: SecretStr = getattr(settings, setting)
    key = value.get_secret_value().strip()
    if not key:
        msg = (
            f"no request went to {host}: its key is missing. Set {variable} and recreate the worker"
        )
        raise PortalKeyError(host, msg)
    if len(key) < SHORTEST or not _TOKEN.fullmatch(key):
        msg = (
            f"no request went to {host}: the text in {variable} is no key. It is too short or "
            "has a sign that no key has, such as a space or a quote. Put the key there again and "
            "recreate the worker"
        )
        raise PortalKeyError(host, msg)
    found = PortalKey.of(variable, key)
    found.hide_in_logs()
    return found


def portal_keys(policies: Mapping[str, HostPolicy], settings: Settings) -> dict[str, PortalKey]:
    """The key of each host that asks for one. Raises PortalKeyError for the first without."""
    return {
        host: portal_key(host, policy.bearer_setting, settings)
        for host, policy in policies.items()
        if policy.bearer_setting is not None
    }


def without_keys(policies: Mapping[str, HostPolicy]) -> dict[str, HostPolicy]:
    """The same policies for a caller that sends nothing to a portal: it needs no key."""
    return {
        host: policy.model_copy(update={"bearer_setting": None})
        for host, policy in policies.items()
    }


_A_DAY: Final = timedelta(days=1)


def key_end(key: str) -> datetime | None:
    """When a key ends, if it is a JWT that says so (`exp`); None for any other text.

    The signature is not checked: the portal does that, and this only warns beforehand."""
    try:
        _, claims, _ = key.split(".")
        said = json.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4)))["exp"]
        if isinstance(said, bool) or not isinstance(said, int | float):
            return None
        ends = datetime.fromtimestamp(said, UTC)
        _ = ends + _A_DAY  # so that it can be said in any zone
    except (ValueError, TypeError, LookupError, ArithmeticError, OSError, RecursionError):
        return None
    return ends

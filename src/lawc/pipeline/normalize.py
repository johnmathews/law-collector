"""Normalised provision text and its hash: what counts as the same text (ADR-0007).

A provision's number, heading and text are normalised before they are stored or
compared, so whitespace jitter, invisible characters and Unicode composition never
look like a change:

1. zero-width characters, the byte-order mark, the word joiner and soft hyphens go;
2. the text is put in Unicode NFC (after step 1, which can make characters adjacent);
3. any run of whitespace containing a line break becomes one `\\n`, any other run one
   space, and leading and trailing whitespace goes.

Punctuation, quotes and case are kept: they can matter in law. An empty number or
heading becomes None.

`provision_hash` is the SHA-256 of the JSON array `[number, heading, text]` of the
normalised values (UTF-8, no spaces), stored as `provision_version.text_sha256`: it
covers every field the row stores, and the JSON keeps field boundaries apart.
`content_hash` leaves the number out; alignment uses it to recognise a moved article.

Changing these rules changes every hash, which needs a migration that recomputes
hashes without emitting events (ADR-0007). docs/pipeline.md §4 states the rules.
"""

import hashlib
import json
import re
import unicodedata

_INVISIBLE = re.compile("[\xad\u200b\u200c\u200d\u2060\ufeff]")
_WHITESPACE = re.compile(r"\s+")
_LINE_BREAKS = frozenset("\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029")


def _space(match: re.Match[str]) -> str:
    return "\n" if _LINE_BREAKS.intersection(match.group()) else " "


def normalize_text(value: str) -> str:
    """The stored form of a provision's text (or of any one field)."""
    value = _INVISIBLE.sub("", value)
    value = unicodedata.normalize("NFC", value)
    return _WHITESPACE.sub(_space, value).strip()


def normalize_optional(value: str | None) -> str | None:
    """The stored form of a number or heading: normalised, and None when empty."""
    if value is None:
        return None
    return normalize_text(value) or None


def _digest(values: list[str | None]) -> str:
    canonical = json.dumps(values, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def provision_hash(number: str | None, heading: str | None, text: str) -> str:
    """`provision_version.text_sha256`: the hash of the normalised number, heading and text."""
    return _digest([normalize_optional(number), normalize_optional(heading), normalize_text(text)])


def content_hash(heading: str | None, text: str) -> str:
    """The hash of the normalised heading and text, without the number."""
    return _digest([normalize_optional(heading), normalize_text(text)])

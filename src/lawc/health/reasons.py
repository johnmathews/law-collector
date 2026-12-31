"""What a run's row says about downloads that brought no document (docs/health.md §3, W80).

A run names its first 50 failed documents with the fetch layer's reason, and its `error` holds
the answer that ended it. These can quote a portal, such as a page's title. So what is
quoted here goes only into the run's own reason, on one line, cut short, and without a `;`,
which ends a sentence of ours (`lawc.health.causes`). A count is the only thing that leaves it.
"""

import re
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

from lawc.fetch.classify import is_web_page

_FETCH = re.compile(r"\bfetch \w+ for \S+: (?P<reason>.+)", re.DOTALL)
_REFUSED = re.compile(r"\bfetch blocked for \S+: (?P<reason>.+)", re.DOTALL)
_ADDRESS = re.compile(r":? https?://\S+$")
MAX_QUOTED = 200


def _named(stats: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    named = stats.get("failed_documents")
    if isinstance(named, Sequence) and not isinstance(named, str):
        yield from (entry for entry in named if isinstance(entry, Mapping))


def _quoted(reason: str) -> str:
    return " ".join(reason.replace(";", ",").split())[:MAX_QUOTED]


def _without_address(entry: Mapping[str, Any]) -> str:
    text = str(entry.get("reason") or "")
    found = _FETCH.search(text)
    return _quoted(_ADDRESS.sub("", found["reason"] if found else text))


def _everywhere(stats: Mapping[str, Any]) -> Iterator[Mapping[str, Any]]:
    """The named failures of the run's normal part and of its look-back."""
    yield from _named(stats)
    if isinstance(back := stats.get("look_back"), Mapping):
        yield from _named(back)


def most_frequent(stats: Mapping[str, Any], stages: Sequence[str]) -> str | None:
    """The reason that the most of the named failures at `stages` have, without the address."""
    counts = Counter(
        _without_address(entry) for entry in _named(stats) if entry.get("stage") in stages
    )
    return next((reason for reason, _ in counts.most_common(1) if reason), None)


def refusal(error: str | None) -> str | None:
    """What the portal answered when it refused the request that ended the run; None when no
    request went out, because the portal was closed already."""
    found = _REFUSED.search(error or "")
    return _quoted(found["reason"]) if found else None


def first_web_page(stats: Mapping[str, Any]) -> str | None:
    """The reason of the first web page among the named failures."""
    reasons = (_without_address(entry) for entry in _everywhere(stats))
    return next((reason for reason in reasons if is_web_page(reason)), None)


def web_pages(stats: Mapping[str, Any], error: str | None) -> int:
    """How many web pages came in place of a document or a list, among the named failures."""
    reasons = [str(entry.get("reason") or "") for entry in _everywhere(stats)]
    return sum(is_web_page(reason) for reason in [*reasons, error or ""])

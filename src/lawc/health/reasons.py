"""What a run's row says about downloads that brought no document (docs/health.md §3, W80).

A run names its first 50 failed documents with the fetch layer's reason, and keeps the answer
of a portal that refused it. These can quote a portal, such as a page's title. So what is
quoted here goes only into the run's own reason, on one line, cut short, and without a `;`,
which ends a sentence of ours (`lawc.health.causes`). No text here counts anything: the run does.
"""

import re
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence
from typing import Any

_FETCH = re.compile(r"fetch \w+ for \S+: (?P<reason>.+)", re.DOTALL)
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
    found = _FETCH.match(text)  # further on, a page's title can hold the same words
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


def quoted(reason: str | None) -> str | None:
    return _quoted(reason) if reason else None


def first_at(stats: Mapping[str, Any], stage: str) -> str | None:
    """The reason of the first named failure at a stage, also of the look-back."""
    named = (entry for entry in _everywhere(stats) if entry.get("stage") == stage)
    return next((_without_address(entry) for entry in named), None)

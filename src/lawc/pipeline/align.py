"""Aligning a document's provisions with its previous version: what was added, removed,
modified or renumbered.

`align(old, new)` is pure and deterministic, and uses each provision at most once (a
matching). Content means the normalised heading and text, without the number. Four
passes, in order:

1. Same path, same heading and text: `unchanged`, or `renumbered` in place (similarity
   1.0, text unchanged) when only the number changed.
2. Moved, content identical: non-empty content that occurs exactly once in the old list
   and once in the new, at different paths, is `renumbered`. This catches an insertion
   that shifts every later article, and keeps repeated boilerplate ("Vervallen.") out.
3. Same path, different content: `modified`.
4. Fuzzy fallback: among what is left, pairs whose word-level `difflib.SequenceMatcher`
   ratio is at least `SIMILARITY_THRESHOLD` are taken greedily, best ratio first, ties
   by old then new position: `renumbered` with `text_changed`. When more than
   `MAX_FUZZY_PAIRS` pairs would need comparing, the pass is skipped and logged.

What is left is `removed` (old) or `added` (new). The result lists the new list's
provisions in document order, then the removed ones in old order. Input order does not
matter: positions come from each item's `ordinal`. docs/pipeline.md §5 explains why.
"""

import logging
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from enum import StrEnum
from typing import Self

from lawc.collectors.base import NormalizedDocument
from lawc.pipeline.normalize import (
    content_hash,
    normalize_optional,
    normalize_text,
    provision_hash,
)

log = logging.getLogger("lawc.pipeline")

SIMILARITY_THRESHOLD = 0.7
"""The least word-level similarity at which two leftover provisions count as one moved."""

MAX_FUZZY_PAIRS = 100_000
"""The most leftover pairs the fuzzy pass compares before it gives up."""


class ChangeOp(StrEnum):
    """What happened to one provision between two versions of a text."""

    UNCHANGED = "unchanged"
    MODIFIED = "modified"
    RENUMBERED = "renumbered"
    ADDED = "added"
    REMOVED = "removed"


@dataclass(frozen=True, slots=True)
class ProvisionItem:
    """One provision, normalised, at a position (`ordinal`) in its document.

    Build it with `ProvisionItem.of`, which normalises; the hashes follow from the fields.
    """

    path: str
    ordinal: int
    number: str | None
    heading: str | None
    text: str
    full_hash: str = field(init=False, repr=False, compare=False)
    content_hash: str = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "full_hash", provision_hash(self.number, self.heading, self.text))
        object.__setattr__(self, "content_hash", content_hash(self.heading, self.text))

    @classmethod
    def of(
        cls, *, path: str, ordinal: int, number: str | None, heading: str | None, text: str
    ) -> Self:
        """An item with its number, heading and text normalised."""
        return cls(
            path=path,
            ordinal=ordinal,
            number=normalize_optional(number),
            heading=normalize_optional(heading),
            text=normalize_text(text),
        )

    @property
    def words(self) -> list[str]:
        """The content as words, for the similarity ratio."""
        return [*(self.heading or "").split(), *self.text.split()]


@dataclass(frozen=True, slots=True)
class AlignedProvision:
    """One step of an alignment: an old provision, a new one, or a pair of them.

    `similarity` is set for `renumbered` (1.0 for an exact move); `text_changed` says
    whether a renumbered provision's heading or text changed too.
    """

    op: ChangeOp
    old: ProvisionItem | None
    new: ProvisionItem | None
    similarity: float | None = None
    text_changed: bool = False


def provision_items(document: NormalizedDocument) -> list[ProvisionItem]:
    """A parsed document's provisions as normalised items, in document order."""
    return [
        ProvisionItem.of(
            path=provision.path,
            ordinal=ordinal,
            number=provision.number,
            heading=provision.heading,
            text=provision.text,
        )
        for ordinal, provision in enumerate(document.provisions)
    ]


def _by_position(items: Iterable[ProvisionItem], side: str) -> list[ProvisionItem]:
    ordered = sorted(items, key=lambda item: (item.ordinal, item.path))
    repeated = sorted(path for path, n in Counter(item.path for item in ordered).items() if n > 1)
    if repeated:
        msg = f"the {side} provisions repeat paths: {', '.join(repeated)}"
        raise ValueError(msg)
    return ordered


def _same_path_pair(old: ProvisionItem, new: ProvisionItem) -> AlignedProvision:
    """A pair at one path: `unchanged`, `renumbered` (only the number moved) or `modified`."""
    if (old.heading, old.text) != (new.heading, new.text):
        return AlignedProvision(ChangeOp.MODIFIED, old, new)
    if old.number != new.number:
        return AlignedProvision(ChangeOp.RENUMBERED, old, new, similarity=1.0)
    return AlignedProvision(ChangeOp.UNCHANGED, old, new)


def _similarity(old: ProvisionItem, new: ProvisionItem, threshold: float) -> float | None:
    """The word-level ratio of two contents, or None when it is below `threshold`."""
    a, b = old.words, new.words
    if not a or not b:
        return None
    matcher = SequenceMatcher(None, a, b, autojunk=False)
    if matcher.real_quick_ratio() < threshold or matcher.quick_ratio() < threshold:
        return None
    ratio = matcher.ratio()
    return ratio if ratio >= threshold else None


def align(
    old: Sequence[ProvisionItem],
    new: Sequence[ProvisionItem],
    *,
    threshold: float = SIMILARITY_THRESHOLD,
    max_fuzzy_pairs: int = MAX_FUZZY_PAIRS,
) -> list[AlignedProvision]:
    """Align `old` with `new` (each with unique paths); see the module docstring."""
    olds, news = _by_position(old, "old"), _by_position(new, "new")
    pairs: dict[str, AlignedProvision] = {}  # keyed by the new item's path
    used_old: set[str] = set()

    def take(pair: AlignedProvision) -> None:
        if pair.old is None or pair.new is None:  # pragma: no cover - only pairs come here
            msg = "only a pair of provisions can be taken"
            raise ValueError(msg)
        pairs[pair.new.path] = pair
        used_old.add(pair.old.path)

    # 1. Same path, same heading and text (compared directly: the number may differ).
    old_by_path = {item.path: item for item in olds}
    for item in news:
        previous = old_by_path.get(item.path)
        if previous is not None and (previous.heading, previous.text) == (item.heading, item.text):
            take(_same_path_pair(previous, item))

    # 2. Content that occurs once on each side, at a different path: a move.
    old_counts = Counter(item.content_hash for item in olds)
    new_counts = Counter(item.content_hash for item in news)
    unique_old = {
        item.content_hash: item
        for item in olds
        if old_counts[item.content_hash] == 1 and item.path not in used_old
    }
    for item in news:
        if item.path in pairs or new_counts[item.content_hash] != 1 or not item.words:
            continue  # an empty text is no evidence of a move
        previous = unique_old.get(item.content_hash)
        if previous is not None and previous.path != item.path:
            take(AlignedProvision(ChangeOp.RENUMBERED, previous, item, similarity=1.0))

    # 3. Same path, different content.
    for item in news:
        previous = old_by_path.get(item.path)
        if item.path not in pairs and previous is not None and previous.path not in used_old:
            take(_same_path_pair(previous, item))

    # 4. Fuzzy fallback among the rest.
    left_old = [item for item in olds if item.path not in used_old]
    left_new = [item for item in news if item.path not in pairs]
    if left_old and left_new:
        if len(left_old) * len(left_new) > max_fuzzy_pairs:
            log.warning(
                "alignment: skipped the fuzzy pass over %d x %d leftover provisions",
                len(left_old),
                len(left_new),
            )
        else:
            candidates = [
                (ratio, previous, item)
                for previous in left_old
                for item in left_new
                if (ratio := _similarity(previous, item, threshold)) is not None
            ]
            candidates.sort(key=lambda c: (-c[0], c[1].ordinal, c[2].ordinal))
            for ratio, previous, item in candidates:
                if previous.path in used_old or item.path in pairs:
                    continue
                changed = previous.content_hash != item.content_hash
                take(AlignedProvision(ChangeOp.RENUMBERED, previous, item, ratio, changed))

    result = [pairs.get(item.path) or AlignedProvision(ChangeOp.ADDED, None, item) for item in news]
    result += [
        AlignedProvision(ChangeOp.REMOVED, item, None) for item in olds if item.path not in used_old
    ]
    return result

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
   `MAX_FUZZY_PAIRS` pairs would need comparing, the pass is skipped and logged. Long
   texts are bounded too: the pass compares the cheapest pairs first and leaves out, and
   logs, those that no longer fit in `MAX_FUZZY_STEPS`. Steps are counted, not timed, so
   the result does not depend on the machine.

What is left is `removed` (old) or `added` (new). The result lists the new list's
provisions in document order, then the removed ones in old order. Input order does not
matter: positions come from each item's `ordinal`. docs/pipeline.md §5 explains why.
"""

import logging
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date
from difflib import SequenceMatcher
from enum import StrEnum
from itertools import accumulate
from typing import Self

from lawc.collectors.base import NormalizedDocument
from lawc.pipeline.normalize import (
    content_hash,
    normalize_optional,
    normalize_text,
    provision_hash,
)
from lawc.vocabulary import ProvisionKind, ProvisionState

log = logging.getLogger("lawc.pipeline")

SIMILARITY_THRESHOLD = 0.7
"""The least word-level similarity at which two leftover provisions count as one moved."""

MAX_FUZZY_PAIRS = 100_000
"""The most leftover pairs the fuzzy pass compares before it gives up."""

MAX_FUZZY_STEPS = 20_000_000
"""The most steps the fuzzy pass takes, over all its pairs: once for the quick check of the
pairs and once for comparing those that pass it. A comparison takes a step for every place
in one text of every word of the other, so two annexes of 200,000 words with tables take
more than a thousand million (W58)."""


class ChangeOp(StrEnum):
    """What happened to one provision between two versions of a text."""

    UNCHANGED = "unchanged"
    MODIFIED = "modified"
    RENUMBERED = "renumbered"
    ADDED = "added"
    REMOVED = "removed"


@dataclass(frozen=True, slots=True)
class ProvisionFacts:
    """What the source says of a provision beside its text. Aligning does not look at it."""

    kind: ProvisionKind | None = None
    extent: tuple[str, ...] | None = None
    source_changed_on: date | None = None
    state: ProvisionState | None = None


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
    facts: ProvisionFacts = ProvisionFacts()
    full_hash: str = field(init=False, repr=False, compare=False)
    content_hash: str = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "full_hash", provision_hash(self.number, self.heading, self.text))
        object.__setattr__(self, "content_hash", content_hash(self.heading, self.text))

    @classmethod
    def of(
        cls,
        *,
        path: str,
        ordinal: int,
        number: str | None,
        heading: str | None,
        text: str,
        facts: ProvisionFacts = ProvisionFacts(),
    ) -> Self:
        """An item with its number, heading and text normalised."""
        return cls(
            path=path,
            ordinal=ordinal,
            number=normalize_optional(number),
            heading=normalize_optional(heading),
            text=normalize_text(text),
            facts=facts,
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
            facts=ProvisionFacts(
                kind=provision.kind,
                extent=provision.extent,
                source_changed_on=provision.source_changed_on,
                state=provision.state,
            ),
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


class _Budget:
    """Steps left to take."""

    def __init__(self, steps: int) -> None:
        self.left = steps

    def take(self, steps: int) -> bool:
        """Take `steps`, or nothing and False when there are not so many left."""
        if steps > self.left:
            return False
        self.left -= steps
        return True


class _Words:
    """A leftover provision's words, and how often each occurs."""

    def __init__(self, item: ProvisionItem) -> None:
        self.item = item
        self.words = item.words
        self.counts = Counter(self.words)


def _ratio(matches: int, old: _Words, new: _Words) -> float:
    return 2.0 * matches / (len(old.words) + len(new.words))


def _may_match(old: _Words, new: _Words, threshold: float) -> bool:
    """Whether the lengths alone allow a ratio of `threshold`."""
    shorter = min(len(old.words), len(new.words))
    return shorter > 0 and _ratio(shorter, old, new) >= threshold


def _common(old: _Words, new: _Words) -> tuple[int, int]:
    """How many words the two have in common in any order, which bounds the matches from
    above; and for each such word its places in one times its places in the other, summed:
    the steps of the first search for a match."""
    fewer, more = sorted((old.counts, new.counts), key=len)
    common = steps = 0
    for word, count in fewer.items():
        if other := more.get(word):
            common += min(count, other)
            steps += count * other
    return common, steps


def _similarity(old: _Words, new: _Words, first_search: int, budget: _Budget) -> float | None:
    """The word-level ratio of two contents, as `SequenceMatcher.ratio` gives it, or None
    when the budget does not hold the steps it takes. `first_search` is what `_common`
    says the first search takes."""
    reading = len(old.words) + len(new.words)
    if reading + first_search > budget.left:
        return None  # before the matcher is built, which reads both texts
    budget.take(len(new.words))
    # What a search may cost, from the start of `old` to each of its words: each word, and
    # every place it has in `new`. A search of part of the texts costs at most its part.
    cost = list(accumulate((1 + new.counts[word] for word in old.words), initial=0))
    matcher = SequenceMatcher(None, old.words, new.words, autojunk=False)
    matches = 0
    ranges = [(0, len(old.words), 0, len(new.words))]
    while ranges:  # `get_matching_blocks`, with the budget
        old_from, old_to, new_from, new_to = ranges.pop()
        if not budget.take(cost[old_to] - cost[old_from]):
            return None
        i, j, size = matcher.find_longest_match(old_from, old_to, new_from, new_to)
        if not size:
            continue
        matches += size
        if old_from < i and new_from < j:
            ranges.append((old_from, i, new_from, j))
        if i + size < old_to and j + size < new_to:
            ranges.append((i + size, old_to, j + size, new_to))
    return _ratio(matches, old, new)


def _fuzzy_candidates(
    left_old: Sequence[ProvisionItem],
    left_new: Sequence[ProvisionItem],
    threshold: float,
    max_steps: int,
) -> list[tuple[float, ProvisionItem, ProvisionItem]]:
    """The pairs whose ratio is at least `threshold`, with it.

    The cheapest pairs go first, so what the budget leaves out is the longest texts, never
    a short article that happens to stand behind one.
    """
    olds, news = [_Words(item) for item in left_old], [_Words(item) for item in left_new]
    pairs = [(old, new) for old in olds for new in news if _may_match(old, new, threshold)]
    pairs.sort(key=lambda pair: min(len(pair[0].counts), len(pair[1].counts)))
    budget = _Budget(max_steps)
    uncompared = 0
    alike: list[tuple[int, _Words, _Words]] = []
    for old, new in pairs:
        if not budget.take(min(len(old.counts), len(new.counts))):
            uncompared += 1
            continue
        common, steps = _common(old, new)
        if _ratio(common, old, new) >= threshold:
            alike.append((steps, old, new))

    alike.sort(key=lambda pair: (pair[0], pair[1].item.ordinal, pair[2].item.ordinal))
    budget = _Budget(max_steps)
    candidates: list[tuple[float, ProvisionItem, ProvisionItem]] = []
    for first_search, old, new in alike:
        ratio = _similarity(old, new, first_search, budget)
        if ratio is None:
            uncompared += 1
        elif ratio >= threshold:
            candidates.append((ratio, old.item, new.item))
    if uncompared:
        log.warning(
            "alignment: left %d of %d leftover pairs uncompared, over the bound of %d steps",
            uncompared,
            len(left_old) * len(left_new),
            max_steps,
        )
    return candidates


def align(
    old: Sequence[ProvisionItem],
    new: Sequence[ProvisionItem],
    *,
    threshold: float = SIMILARITY_THRESHOLD,
    max_fuzzy_pairs: int = MAX_FUZZY_PAIRS,
    max_fuzzy_steps: int = MAX_FUZZY_STEPS,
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
            candidates = _fuzzy_candidates(left_old, left_new, threshold, max_fuzzy_steps)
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

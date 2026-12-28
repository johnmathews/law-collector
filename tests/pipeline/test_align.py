"""Aligning a provision list with its previous version: examples, then properties.

The property tests (Hypothesis) check what must hold for any input: identity is no
change, a pure renumbering is all `renumbered`, every provision is used exactly once,
and neither metadata, whitespace nor input order changes the result. The similarity pass
gives what `difflib` gives, and does a bounded amount of work however long the texts are
(W58).
"""

import logging
import random
import sys
from bisect import bisect_left
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, date, datetime
from difflib import SequenceMatcher
from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from lawc.collectors.base import NormalizedDocument
from lawc.pipeline import AlignedProvision, ChangeOp, ProvisionItem, align, provision_items

Spec = tuple[str, str]  # (path, text); the number is the path without "art"

A = "De minister stelt regels over de inrichting van het register."
B = "Een besluit wordt bekendgemaakt in de Staatscourant binnen twee weken."
C = "Deze wet treedt in werking op een bij koninklijk besluit te bepalen tijdstip."
D = "Bij algemene maatregel van bestuur worden nadere regels gesteld over de vergoeding."
VERVALLEN = "Vervallen."


def items(specs: Sequence[Spec]) -> list[ProvisionItem]:
    return [
        ProvisionItem.of(
            path=path, ordinal=i, number=path.removeprefix("art"), heading=None, text=text
        )
        for i, (path, text) in enumerate(specs)
    ]


def ops(aligned: Sequence[AlignedProvision]) -> list[tuple[str, str | None, str | None]]:
    return [
        (pair.op.value, pair.old.path if pair.old else None, pair.new.path if pair.new else None)
        for pair in aligned
    ]


# --- examples ------------------------------------------------------------------- #


def test_the_same_text_is_unchanged() -> None:
    old = items([("art1", A), ("art2", B)])
    assert ops(align(old, old)) == [("unchanged", "art1", "art1"), ("unchanged", "art2", "art2")]


def test_new_text_at_the_same_path_is_modified() -> None:
    aligned = align(items([("art1", A), ("art2", B)]), items([("art1", A), ("art2", C)]))
    assert ops(aligned) == [("unchanged", "art1", "art1"), ("modified", "art2", "art2")]


def test_a_new_number_at_the_same_path_is_a_renumbering() -> None:
    # Same path, same heading and text, another number: renumbered in place, not modified.
    old = [ProvisionItem.of(path="art1", ordinal=0, number="1", heading="Kop", text=A)]
    new = [ProvisionItem.of(path="art1", ordinal=0, number="1a", heading="Kop", text=A)]
    [pair] = align(old, new)
    assert (pair.op, pair.similarity, pair.text_changed) == (ChangeOp.RENUMBERED, 1.0, False)
    assert (pair.old, pair.new) == (old[0], new[0])


def test_a_new_number_and_a_new_text_at_the_same_path_is_modified() -> None:
    old = [ProvisionItem.of(path="art1", ordinal=0, number="1", heading=None, text=A)]
    new = [ProvisionItem.of(path="art1", ordinal=0, number="1a", heading=None, text=B)]
    assert ops(align(old, new)) == [("modified", "art1", "art1")]


def test_added_and_removed() -> None:
    aligned = align(items([("art1", A), ("art2", B)]), items([("art1", A), ("art3", C)]))
    assert ops(aligned) == [
        ("unchanged", "art1", "art1"),
        ("added", None, "art3"),
        ("removed", "art2", None),
    ]


def test_an_article_moved_to_a_free_path_is_renumbered() -> None:
    aligned = align(
        items([("art1", A), ("art2", B), ("art3", C)]),
        items([("art1", A), ("art2", B), ("art4", C)]),
    )
    assert ops(aligned)[-1] == ("renumbered", "art3", "art4")
    renumbered = aligned[-1]
    assert renumbered.similarity == 1.0
    assert renumbered.text_changed is False


def test_an_insertion_that_shifts_later_articles_renumbers_them() -> None:
    aligned = align(
        items([("art1", A), ("art2", B), ("art3", C)]),
        items([("art1", A), ("art2", D), ("art3", B), ("art4", C)]),
    )
    assert ops(aligned) == [
        ("unchanged", "art1", "art1"),
        ("added", None, "art2"),
        ("renumbered", "art2", "art3"),
        ("renumbered", "art3", "art4"),
    ]


def test_a_deletion_that_shifts_later_articles_renumbers_them() -> None:
    aligned = align(
        items([("art1", A), ("art2", B), ("art3", C)]),
        items([("art1", B), ("art2", C)]),
    )
    assert ops(aligned) == [
        ("renumbered", "art2", "art1"),
        ("renumbered", "art3", "art2"),
        ("removed", "art1", None),
    ]


def test_two_swapped_articles_are_both_renumbered() -> None:
    aligned = align(items([("art1", A), ("art2", B)]), items([("art1", B), ("art2", A)]))
    assert ops(aligned) == [("renumbered", "art2", "art1"), ("renumbered", "art1", "art2")]


def test_repeated_boilerplate_is_never_taken_for_a_move() -> None:
    aligned = align(
        items([("art5", VERVALLEN), ("art6", A), ("art7", VERVALLEN)]),
        items([("art5", VERVALLEN), ("art6", VERVALLEN), ("art7", VERVALLEN)]),
    )
    assert ops(aligned) == [
        ("unchanged", "art5", "art5"),
        ("modified", "art6", "art6"),
        ("unchanged", "art7", "art7"),
    ]
    aligned = align(
        items([("art1", VERVALLEN), ("art2", VERVALLEN), ("art3", A)]),
        items([("art1", B), ("art2", VERVALLEN), ("art3", VERVALLEN)]),
    )
    assert ops(aligned) == [
        ("modified", "art1", "art1"),
        ("unchanged", "art2", "art2"),
        ("modified", "art3", "art3"),
    ]


def test_a_renumbered_and_amended_article_is_matched_by_similarity() -> None:
    amended = D.replace("de vergoeding", "de hoogte van de vergoeding")
    aligned = align(items([("art1", A), ("art2", D)]), items([("art1", A), ("art7", amended)]))
    assert ops(aligned) == [("unchanged", "art1", "art1"), ("renumbered", "art2", "art7")]
    pair = aligned[1]
    assert pair.text_changed is True
    assert pair.similarity is not None and 0.7 <= pair.similarity < 1.0


def test_unrelated_texts_below_the_threshold_are_removed_and_added() -> None:
    aligned = align(items([("art2", A)]), items([("art9", C)]))
    assert ops(aligned) == [("added", None, "art9"), ("removed", "art2", None)]


def test_the_fuzzy_pass_takes_the_best_match_first() -> None:
    near = D.replace("nadere", "verdere")
    far = D.replace("nadere regels gesteld", "regels gegeven")
    aligned = align(items([("art2", D)]), items([("art8", far), ("art9", near)]))
    assert ops(aligned) == [("added", None, "art8"), ("renumbered", "art2", "art9")]


def test_the_fuzzy_pass_is_skipped_past_its_budget() -> None:
    amended = D.replace("de vergoeding", "de hoogte van de vergoeding")
    aligned = align(items([("art2", D)]), items([("art7", amended)]), max_fuzzy_pairs=0)
    assert ops(aligned) == [("added", None, "art7"), ("removed", "art2", None)]


def test_empty_texts_are_never_matched_by_similarity() -> None:
    aligned = align(items([("art2", "")]), items([("art3", "")]))
    assert ops(aligned) == [("added", None, "art3"), ("removed", "art2", None)]


# --- the bound on the similarity pass (W58) ---------------------------------------- #


class CountingMatcher(SequenceMatcher[str]):
    """`SequenceMatcher` that counts the steps of its inner loop: for each word of the
    range, the places of that word in the other text before the range's end. It counts the
    words it is built from too: building it reads them all."""

    a: Sequence[str]
    b: Sequence[str]
    b2j: dict[str, list[int]]
    steps = 0

    def __init__(
        self, isjunk: None, a: Sequence[str], b: Sequence[str], autojunk: bool = True
    ) -> None:
        CountingMatcher.steps += len(b)
        super().__init__(isjunk, a, b, autojunk)

    def find_longest_match(
        self, alo: int = 0, ahi: int | None = None, blo: int = 0, bhi: int | None = None
    ) -> Any:
        end = len(self.b) if bhi is None else bhi
        for word in self.a[alo:ahi]:
            CountingMatcher.steps += 1 + sum(1 for j in self.b2j.get(word, ()) if j < end)
        return super().find_longest_match(alo, ahi, blo, bhi)


@pytest.fixture
def counted(monkeypatch: pytest.MonkeyPatch) -> type[CountingMatcher]:
    # By name in `sys.modules`: `lawc.pipeline.align` is the function.
    monkeypatch.setattr(sys.modules["lawc.pipeline.align"], "SequenceMatcher", CountingMatcher)
    monkeypatch.setattr(CountingMatcher, "steps", 0)
    return CountingMatcher


def _table(rows: int, *, first: str) -> str:
    """A text like an annex's table: long, of few different words, so each word of one text
    is found in thousands of places of the other. `first` keeps two of them different."""
    return " ".join([first, *("0 | 1 |" for _ in range(rows))])


def test_two_very_long_texts_are_not_compared(
    counted: type[CountingMatcher], caplog: pytest.LogCaptureFixture
) -> None:
    old, new = _table(20_000, first="old"), _table(20_000, first="new")
    with caplog.at_level(logging.WARNING, logger="lawc.pipeline"):
        aligned = align(items([("anx1", old)]), items([("anx2", new)]))
    assert ops(aligned) == [("added", None, "anx2"), ("removed", "anx1", None)]
    assert counted.steps == 0  # it is clear before the first step that it does not fit
    [record] = caplog.records
    assert "left 1 of 1 leftover pairs uncompared" in record.getMessage()
    assert "|" not in record.getMessage()  # never the text itself


def test_a_short_pair_is_compared_whatever_long_pair_stands_before_it() -> None:
    amended = D.replace("de vergoeding", "de hoogte van de vergoeding")
    old = items([("anx1", _table(500, first="old")), ("art2", D)])
    new = items([("anx2", _table(500, first="new")), ("art7", amended)])
    assert ops(align(old, new, max_fuzzy_steps=10_000)) == [
        ("added", None, "anx2"),
        ("renumbered", "art2", "art7"),
        ("removed", "anx1", None),
    ]
    # Within the bound, the long pair is a move too.
    assert ops(align(old, new)) == [
        ("renumbered", "anx1", "anx2"),
        ("renumbered", "art2", "art7"),
    ]


def test_the_cheapest_pairs_are_compared_first() -> None:
    def moved(old: Sequence[Spec], new: Sequence[Spec], steps: int) -> list[str]:
        aligned = align(items(old), items(new), max_fuzzy_steps=steps)
        return [pair.old.path for pair in aligned if pair.old and pair.new]

    long_old, long_new = ("anx1", _table(50, first="old")), ("anx2", _table(50, first="new"))
    enough = bisect_left(
        range(1_000_000), True, key=lambda steps: bool(moved([long_old], [long_new], steps))
    )
    amended = D.replace("de vergoeding", "de hoogte van de vergoeding")
    # The bound holds the long pair alone, but not both: the short one is not the victim.
    both = moved([long_old, ("art2", D)], [long_new, ("art7", amended)], enough)
    assert both == ["art2"]


def test_every_step_counts_to_the_last_one() -> None:
    # 100 different words, then one more. The first search finds all of them: 101 steps to
    # read the new text, one for each old word and one for its place in the new text.
    old = items([(f"art{i}", " ".join(f"{i}w{n}" for n in range(100))) for i in range(2)])
    new = items([(f"new{i}", " ".join(f"{i}w{n}" for n in range(101))) for i in range(2)])
    for steps, moves in ((300, 0), (301, 1), (601, 1), (602, 2)):
        aligned = align(old, new, max_fuzzy_steps=steps)
        assert sum(pair.op is ChangeOp.RENUMBERED for pair in aligned) == moves, steps


def test_many_long_pairs_together_stay_within_the_bound(counted: type[CountingMatcher]) -> None:
    old = items([(f"anx{i}", _table(300, first=f"old{i}")) for i in range(12)])
    new = items([(f"app{i}", _table(300, first=f"new{i}")) for i in range(12)])
    aligned = align(old, new, max_fuzzy_steps=3_000_000)  # one pair takes about 800,000
    moved = [pair for pair in aligned if pair.op is ChangeOp.RENUMBERED]
    assert 1 <= len(moved) < 12
    assert 0 < counted.steps <= 3_000_000


def test_a_comparison_that_keeps_splitting_stops_at_the_bound(
    counted: type[CountingMatcher],
) -> None:
    # Every match is one word long, so the texts are searched again for each word.
    old = " ".join(f"w{i} x{i}" for i in range(400))
    new = " ".join(f"w{i} y{i % 7} x{i}" if i % 2 else f"w{i} x{i}" for i in range(400))
    whole = align(items([("art1", old)]), items([("art2", new)]))
    assert ops(whole) == [("renumbered", "art1", "art2")]
    needed = counted.steps
    assert needed > 3 * len(old.split())  # more than the first search costs
    counted.steps = 0
    cut = align(items([("art1", old)]), items([("art2", new)]), max_fuzzy_steps=needed // 2)
    assert ops(cut) == [("added", None, "art2"), ("removed", "art1", None)]
    assert counted.steps <= needed // 2


def test_the_quick_check_of_many_long_pairs_is_bounded(caplog: pytest.LogCaptureFixture) -> None:
    # No pair is alike, but telling so takes a look at every different word of both.
    old = items([(f"anx{i}", " ".join(f"o{i}w{n}" for n in range(200))) for i in range(20)])
    new = items([(f"app{i}", " ".join(f"n{i}w{n}" for n in range(200))) for i in range(20)])
    with caplog.at_level(logging.WARNING, logger="lawc.pipeline"):
        aligned = align(old, new, max_fuzzy_steps=1_000)
    assert Counter(pair.op for pair in aligned) == {ChangeOp.ADDED: 20, ChangeOp.REMOVED: 20}
    [record] = caplog.records
    assert "left 395 of 400 leftover pairs uncompared" in record.getMessage()


def test_nothing_is_logged_when_every_pair_is_compared(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="lawc.pipeline"):
        align(items([("art2", A)]), items([("art9", C)]))
    assert caplog.records == []


def test_a_document_becomes_items_in_order() -> None:
    document = _document([("art1", "  Een  tekst. "), ("art2", B)])
    converted = provision_items(document)
    assert [(item.path, item.ordinal, item.text) for item in converted] == [
        ("art1", 0, "Een tekst."),
        ("art2", 1, B),
    ]


def test_items_need_unique_paths() -> None:
    with pytest.raises(ValueError, match="art1"):
        align(items([("art1", A), ("art1", B)]), [])


# --- properties ------------------------------------------------------------------ #

VOCABULARY = [
    "de",
    "het",
    "een",
    "wet",
    "artikel",
    "lid",
    "minister",
    "regels",
    "gesteld",
    "bij",
    "krachtens",
    "algemene",
    "maatregel",
    "bestuur",
    "vergoeding",
    "register",
    "besluit",
    "staatscourant",
    "termijn",
    "weken",
    "college",
    "gemeente",
    "provincie",
    "verordening",
    "ontheffing",
    "vergunning",
    "aanvraag",
    "beschikking",
]
TEXTS = st.lists(st.sampled_from(VOCABULARY), min_size=1, max_size=20).map(" ".join)


@st.composite
def documents(
    draw: st.DrawFn, *, min_size: int = 0, max_size: int = 10, unique_texts: bool = False
) -> list[ProvisionItem]:
    texts = draw(st.lists(TEXTS, min_size=min_size, max_size=max_size, unique=unique_texts))
    headings = draw(st.lists(st.none() | TEXTS, min_size=len(texts), max_size=len(texts)))
    return [
        ProvisionItem.of(
            path=f"art{i + 1}", ordinal=i, number=str(i + 1), heading=heading, text=text
        )
        for i, (text, heading) in enumerate(zip(texts, headings, strict=True))
    ]


def _renumber(document: Sequence[ProvisionItem], paths: Sequence[str]) -> list[ProvisionItem]:
    return [
        ProvisionItem.of(
            path=path,
            ordinal=item.ordinal,
            number=path.removeprefix("art"),
            heading=item.heading,
            text=item.text,
        )
        for item, path in zip(document, paths, strict=True)
    ]


def _check_matching(
    old: Sequence[ProvisionItem], new: Sequence[ProvisionItem], aligned: Sequence[AlignedProvision]
) -> None:
    olds = Counter(pair.old.path for pair in aligned if pair.old is not None)
    news = Counter(pair.new.path for pair in aligned if pair.new is not None)
    assert olds == Counter(item.path for item in old)
    assert news == Counter(item.path for item in new)
    for pair in aligned:
        assert (pair.old is None) == (pair.op is ChangeOp.ADDED)
        assert (pair.new is None) == (pair.op is ChangeOp.REMOVED)


def _canonical(aligned: Sequence[AlignedProvision]) -> list[tuple[str, str | None, str | None]]:
    return sorted(ops(aligned), key=lambda op: (op[0], op[1] or "", op[2] or ""))


@given(documents())
def test_identity_alignment_has_no_changes(document: list[ProvisionItem]) -> None:
    aligned = align(document, document)
    assert {pair.op for pair in aligned} <= {ChangeOp.UNCHANGED}
    assert len(aligned) == len(document)


@given(documents(), documents())
def test_alignment_is_a_matching(old: list[ProvisionItem], new: list[ProvisionItem]) -> None:
    _check_matching(old, new, align(old, new))


def _by_difflib(
    old: Sequence[ProvisionItem], new: Sequence[ProvisionItem]
) -> dict[tuple[str, str], float]:
    """The moves of the similarity pass as `difflib` alone gives them: every pair whose
    ratio is at least 0.7, best first. For lists without a path or content in common."""
    found = []
    for a in old:
        for b in new:
            ratio = SequenceMatcher(None, a.words, b.words, autojunk=False).ratio()
            if ratio >= 0.7:
                found.append((-ratio, a.ordinal, b.ordinal, a.path, b.path))
    taken: dict[tuple[str, str], float] = {}
    for negative, _, _, a_path, b_path in sorted(found):
        if all(a_path != a and b_path != b for a, b in taken):
            taken[a_path, b_path] = -negative
    return taken


@given(documents(min_size=1), st.data())
def test_within_the_bound_the_similarity_pass_gives_what_difflib_gives(
    old: list[ProvisionItem], data: st.DataObject
) -> None:
    new = []
    for item in old:  # each text moved, with a few words changed
        words = item.text.split()
        for at in data.draw(st.lists(st.integers(0, len(words) - 1), max_size=3)):
            words[at] = data.draw(st.sampled_from(VOCABULARY))
        new.append(
            ProvisionItem.of(
                path=f"new{item.ordinal}",
                ordinal=item.ordinal,
                number=None,
                heading=item.heading,
                text=" ".join(["nieuw", *words]),  # so no content is the same as an old one
            )
        )
    moved = {
        (pair.old.path, pair.new.path): pair.similarity
        for pair in align(old, new)
        if pair.old and pair.new
    }
    assert moved == _by_difflib(old, new)


@given(documents(), documents(), st.integers(0, 2_000), st.randoms(use_true_random=False))
def test_with_any_bound_the_result_is_a_matching_whatever_the_input_order(
    old: list[ProvisionItem], new: list[ProvisionItem], steps: int, rng: random.Random
) -> None:
    aligned = align(old, new, max_fuzzy_steps=steps)
    _check_matching(old, new, aligned)
    shuffled_old, shuffled_new = list(old), list(new)
    rng.shuffle(shuffled_old)
    rng.shuffle(shuffled_new)
    again = align(shuffled_old, shuffled_new, max_fuzzy_steps=steps)
    assert _canonical(again) == _canonical(aligned)


@given(documents(min_size=1, unique_texts=True))
def test_moving_every_article_to_new_paths_is_all_renumbered(old: list[ProvisionItem]) -> None:
    new = _renumber(old, [f"art{100 + i}" for i in range(len(old))])
    aligned = align(old, new)
    assert {pair.op for pair in aligned} == {ChangeOp.RENUMBERED}
    assert all(pair.text_changed is False for pair in aligned)


@given(documents(min_size=1))
def test_new_numbers_at_the_same_paths_are_all_renumbered_in_place(
    old: list[ProvisionItem],
) -> None:
    new = [
        ProvisionItem.of(
            path=item.path,
            ordinal=item.ordinal,
            number=f"{item.number}a",
            heading=item.heading,
            text=item.text,
        )
        for item in old
    ]
    aligned = align(old, new)
    assert {pair.op for pair in aligned} == {ChangeOp.RENUMBERED}
    assert all(pair.old and pair.new and pair.old.path == pair.new.path for pair in aligned)
    assert all(pair.text_changed is False and pair.similarity == 1.0 for pair in aligned)


@given(documents(min_size=2, unique_texts=True), st.randoms(use_true_random=False))
def test_a_cyclic_shift_of_existing_paths_is_all_renumbered(
    old: list[ProvisionItem], rng: random.Random
) -> None:
    order = [item.path for item in old]
    rng.shuffle(order)
    shift = {order[i]: order[(i + 1) % len(order)] for i in range(len(order))}
    new = _renumber(old, [shift[item.path] for item in old])
    aligned = align(old, new)
    assert {pair.op for pair in aligned} == {ChangeOp.RENUMBERED}
    assert {(pair.old.path, pair.new.path) for pair in aligned if pair.old and pair.new} == set(
        shift.items()
    )


@given(documents(), documents(), st.randoms(use_true_random=False))
def test_input_order_does_not_change_the_result(
    old: list[ProvisionItem], new: list[ProvisionItem], rng: random.Random
) -> None:
    expected = _canonical(align(old, new))
    shuffled_old, shuffled_new = list(old), list(new)
    rng.shuffle(shuffled_old)
    rng.shuffle(shuffled_new)
    assert _canonical(align(shuffled_old, shuffled_new)) == expected


@given(documents(), st.data())
def test_whitespace_jitter_changes_nothing(
    document: list[ProvisionItem], data: st.DataObject
) -> None:
    spaces = st.sampled_from(["  ", "\t", "\xa0", " \u200b"])
    jittered = [
        ProvisionItem.of(
            path=item.path,
            ordinal=item.ordinal,
            number=f" {item.number} ",
            heading=item.heading,
            text=data.draw(spaces) + item.text.replace(" ", data.draw(spaces)) + " ",
        )
        for item in document
    ]
    assert {pair.op for pair in align(document, jittered)} <= {ChangeOp.UNCHANGED}


@given(documents(min_size=1), st.data())
def test_dropping_one_article_removes_exactly_that_one(
    old: list[ProvisionItem], data: st.DataObject
) -> None:
    dropped = data.draw(st.integers(0, len(old) - 1))
    new = [item for i, item in enumerate(old) if i != dropped]
    aligned = align(old, new)
    assert Counter(pair.op for pair in aligned) == Counter(
        {ChangeOp.UNCHANGED: len(old) - 1, ChangeOp.REMOVED: 1}
    )
    [removed] = [pair for pair in aligned if pair.op is ChangeOp.REMOVED]
    assert removed.old is not None and removed.old.path == old[dropped].path


def _document(specs: Sequence[Spec], **expression: object) -> NormalizedDocument:
    fields: dict[str, object] = {
        "native_id": "A@1",
        "language": "nl",
        "title": "Wet A",
        "valid_from": date(2026, 1, 1),
        "source_declared": True,
        "authoritative": False,
        "source_url": "https://toy.example.test/docs/A.json",
        "retrieved_at": datetime(2026, 12, 14, tzinfo=UTC),
        "raw_sha256": "0" * 64,
        "source_format": "toy-json",
        "schema_version": "toy-1",
    }
    fields.update(expression)
    return NormalizedDocument.model_validate(
        {
            "work": {"jurisdiction": "XX", "native_id": "A", "type": "act"},
            "expression": fields,
            "provisions": [
                {"path": path, "number": path.removeprefix("art"), "text": text}
                for path, text in specs
            ],
        }
    )


@given(
    st.lists(TEXTS, max_size=8),
    st.datetimes(timezones=st.just(UTC)),
    st.text(min_size=1, max_size=20),
    st.sampled_from(["0" * 64, "a" * 64]),
    st.none() | st.dates(min_value=date(2026, 1, 2)),
    st.dictionaries(st.text(max_size=5), st.integers(), max_size=3),
)
def test_expression_metadata_never_changes_the_alignment(
    texts: list[str],
    retrieved_at: datetime,
    title: str,
    raw_sha256: str,
    valid_to: date | None,
    metadata: dict[str, int],
) -> None:
    specs = [(f"art{i + 1}", text) for i, text in enumerate(texts)]
    before = _document(specs)
    after = _document(
        specs,
        retrieved_at=retrieved_at,
        title=title,
        raw_sha256=raw_sha256,
        valid_to=valid_to,
        metadata=metadata,
        source_url="https://mirror.example.test/A.json",
    )
    aligned = align(provision_items(before), provision_items(after))
    assert {pair.op for pair in aligned} <= {ChangeOp.UNCHANGED}

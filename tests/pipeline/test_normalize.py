"""Normalisation and the provision hash: what counts as the same text (ADR-0007)."""

import re

from hypothesis import given
from hypothesis import strategies as st

from lawc.pipeline import content_hash, normalize_optional, normalize_text, provision_hash

SEPARATORS = st.sampled_from([" ", "  ", "\t", "\xa0", " \t ", "\u2009"])
WORDS = st.lists(
    st.text(
        alphabet=st.characters(blacklist_categories=("Z", "C")),
        min_size=1,
        max_size=8,
    ),
    min_size=1,
    max_size=12,
)


def test_whitespace_runs_collapse_and_line_breaks_survive() -> None:
    assert normalize_text("  Een\t twee\xa0 drie \r\n\r\n vier  ") == "Een twee drie\nvier"
    assert normalize_text("a\u2028b\u2029c") == "a\nb\nc"


def test_invisible_characters_are_removed() -> None:
    assert normalize_text("ver\xadval\u200blen\ufeff.\u200d") == "vervallen."


def test_text_is_put_in_nfc() -> None:
    assert normalize_text("e\u0301") == "é"


def test_punctuation_and_case_are_kept() -> None:
    assert normalize_text("“Artikel” — LID") == "“Artikel” — LID"


def test_blank_numbers_and_headings_become_none() -> None:
    assert normalize_optional(None) is None
    assert normalize_optional(" \t\u200b ") is None
    assert normalize_optional(" 5 ") == "5"


def test_the_hash_covers_number_heading_and_text() -> None:
    base = provision_hash("1", "Kop", "Tekst.")
    assert re.fullmatch(r"[0-9a-f]{64}", base)
    assert provision_hash("2", "Kop", "Tekst.") != base
    assert provision_hash("1", "Andere kop", "Tekst.") != base
    assert provision_hash("1", "Kop", "Andere tekst.") != base
    assert provision_hash(" 1", "Kop ", "Tekst.\u200b") == base


def test_the_hash_keeps_field_boundaries() -> None:
    assert provision_hash("1", "ab", "c") != provision_hash("1", "a", "bc")
    assert provision_hash(None, "x", "y") != provision_hash("x", None, "y")
    assert provision_hash(None, None, "y") == provision_hash("", " ", "y")


def test_the_content_hash_ignores_the_number() -> None:
    assert content_hash("Kop", "Tekst.") == content_hash(" Kop", "Tekst. ")
    assert content_hash("Kop", "Tekst.") != content_hash(None, "Tekst.")


@given(st.text())
def test_normalising_twice_changes_nothing(value: str) -> None:
    once = normalize_text(value)
    assert normalize_text(once) == once


@given(WORDS, st.data())
def test_whitespace_jitter_gives_the_same_text_and_hash(
    words: list[str], data: st.DataObject
) -> None:
    plain = " ".join(words)
    jittered = "".join(word + data.draw(SEPARATORS) for word in words)
    assert normalize_text(jittered) == normalize_text(plain)
    assert provision_hash("1", None, jittered) == provision_hash("1", None, plain)

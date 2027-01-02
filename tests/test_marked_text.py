"""The signs around removed and new words, and the same text in colours."""

import pytest

from lawc.marked_text import is_marked, redline_html


@pytest.mark.parametrize(
    ("text", "html"),
    [
        ("Richtlijn [-79-]{+2009+}/EG", "Richtlijn <del>79</del><ins>2009</ins>/EG"),
        ("[-[Vervallen]-]\n{+een\ntwee+}", "<del>[Vervallen]</del>\n<ins>een\ntwee</ins>"),
        ("a < b & [-<i>-]", "a &lt; b &amp; <del>&lt;i&gt;</del>"),
        ("geen wijziging", "geen wijziging"),
    ],
)
def test_signs_become_del_and_ins(text: str, html: str) -> None:
    assert redline_html(text) == html


@pytest.mark.parametrize(("metadata", "marked"), [({}, False), ({"marked_changes": True}, True)])
def test_only_the_metadata_says_that_a_text_is_marked(
    metadata: dict[str, bool], marked: bool
) -> None:
    assert is_marked(metadata) is marked

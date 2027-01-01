"""`collapse` works through a long text in portions, with the result of doing it whole."""

import pytest

from lawc.collectors.eu_cellar import text


@pytest.mark.parametrize(
    "value",
    ["", " \n ", "a", " a  b\tc\n", "a b c d", "a b c d ", " a b c d e f g", "a\u00a0b \u2003c  d"],
)
@pytest.mark.parametrize("words", [1, 2, 3, 100])
def test_collapse_in_portions_equals_collapse_at_once(
    value: str, words: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(text, "WORDS", words)
    assert text.collapse(value) == " ".join(value.split())

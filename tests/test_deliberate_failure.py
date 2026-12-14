"""Temporary: proves CI goes red on a failing test (W1 acceptance). Reverted next commit."""


def test_deliberately_fails() -> None:
    assert 1 + 1 == 3, "deliberate failure to show CI turns red"

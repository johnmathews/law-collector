"""The list of topics and the rule, held to the saved answers of the test that chose them."""

import json
from pathlib import Path
from typing import Any

import pytest

from lawc.topics.model import TOPIC_IDS, TOPICS
from lawc.topics.rule import CUTOFF, MOST_TOPICS, Answer, topics_of

EVIDENCE = Path(__file__).resolve().parents[2] / "docs/research/law-topics"


def _answer(choice: str | None, yes: dict[str, float], choices: dict[str, float]) -> Answer:
    none = dict.fromkeys(TOPIC_IDS, 0.0)
    return Answer(none | yes, choice, none | choices)


def _saved() -> list[dict[str, Any]]:
    lines = (EVIDENCE / "answers.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def test_the_list_is_the_one_that_was_tested() -> None:
    tested = json.loads((EVIDENCE / "topics.json").read_text(encoding="utf-8"))
    ours = [(t.id, {"en": t.en, "nl": t.nl, "covers": t.covers}) for t in TOPICS]
    assert ours == list(tested.items())


def test_the_ids_and_names_are_all_different() -> None:
    assert len(set(TOPIC_IDS)) == len({t.en for t in TOPICS}) == len({t.nl for t in TOPICS}) == 31


@pytest.mark.parametrize(
    ("answer", "topics"),
    [
        # The choice comes first, also with little evidence, and the rest by evidence.
        (_answer("tax", {"food": 0.95, "health": 0.97}, {"tax": 0.3}), ("tax", "health", "food")),
        # Exactly the cut-off counts, also where the sum is not exact in binary.
        (_answer("tax", {"customs": 0.89, "food": 0.90}, {}), ("tax", "food")),
        (_answer("tax", {"food": 0.3}, {"food": 0.3}), ("tax", "food")),
        # Without a choice, evidence can still give a topic.
        (_answer(None, {"food": 0.95}, {}), ("food",)),
        (_answer(None, {"food": 0.5}, {"food": 0.1}), ()),
        # Equal evidence goes by the plain "yes", then by the order of the list.
        (_answer(None, {"tax": 0.95, "food": 0.9}, {"tax": 0.5, "food": 0.5}), ("tax", "food")),
        (_answer(None, {"food": 0.95, "tax": 0.95}, {}), ("tax", "food")),
        # Never more than three.
        (
            _answer("ip", {"food": 1.0, "tax": 1.0, "health": 1.0}, {}),
            ("ip", "tax", "health"),
        ),
    ],
)
def test_the_rule(answer: Answer, topics: tuple[str, ...]) -> None:
    assert topics_of(answer) == topics


def test_another_cutoff_needs_no_new_answer() -> None:
    answer = _answer("tax", {"food": 0.87}, {})
    assert topics_of(answer) == ("tax",)
    assert topics_of(answer, 0.86) == ("tax", "food")


def test_the_saved_answers_pass_the_marks_in_each_source() -> None:
    saved = _saved()
    for source in ("nl_bwb", "nl_op", "eu_cellar"):
        rows = [row for row in saved if row["source"] == source]
        assert len(rows) == 320
        given = [
            set(topics_of(_answer(r["jev"]["choice"], r["jev"]["yes"], _choices(r)))) for r in rows
        ]
        assert max(map(len, given)) <= MOST_TOPICS
        for reader in ("reader1", "reader2"):
            read = [set(row[reader]) for row in rows]
            pairs = list(zip(given, read, strict=True))
            assert sum(bool(g & r) or not (g or r) for g, r in pairs) / len(rows) >= 0.95
            assert sum(len(g & r) for g, r in pairs) / sum(map(len, given)) >= 0.90


def test_the_saved_answers_give_the_number_of_wrong_topics_that_the_research_states() -> None:
    wrong = 0
    for row in _saved():
        given = set(topics_of(_answer(row["jev"]["choice"], row["jev"]["yes"], _choices(row))))
        wrong += len(given - set(row["reader1"])) + len(given - set(row["reader2"]))
    assert (CUTOFF, wrong / 2) == (0.90, 69.5)


def _choices(row: dict[str, Any]) -> dict[str, float]:
    return {topic: p for topic, p in row["jev"]["p"].items() if topic != "none"}

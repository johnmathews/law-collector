"""`scripts/topic_scores.py`: the saved answers give the scores that the research doc states."""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "topic_scores", ROOT / "scripts" / "topic_scores.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["topic_scores"] = module
    spec.loader.exec_module(module)
    return module


topic_scores = _load()
ORDER = ["tax", "customs", "food", "health", "ip"]


def _answer(choice: str | None, yes: dict[str, float], p: dict[str, float]) -> dict[str, Any]:
    return {"choice": choice, "yes": yes, "p": p}


def test_the_choice_comes_first_and_the_rest_by_evidence() -> None:
    answer = _answer("tax", {"customs": 0.9, "food": 0.95, "health": 0.97}, {"tax": 0.8})
    assert topic_scores.topics_from_jev(answer, 0.90, ORDER) == ["tax", "health", "food"]


def test_a_topic_below_the_cutoff_stays_out() -> None:
    answer = _answer("tax", {"customs": 0.89, "food": 0.90}, {"tax": 0.8})
    assert topic_scores.topics_from_jev(answer, 0.90, ORDER) == ["tax", "food"]


def test_the_choice_probability_adds_to_the_evidence() -> None:
    answer = _answer("tax", {"ip": 0.5}, {"tax": 0.8, "ip": 0.2})
    assert topic_scores.topics_from_jev(answer, 0.90, ORDER) == ["tax", "ip"]


def test_no_choice_and_no_evidence_gives_no_topic() -> None:
    assert topic_scores.topics_from_jev(_answer(None, {"tax": 0.3}, {}), 0.90, ORDER) == []


def test_a_document_without_a_topic_is_right_only_if_the_reader_agrees() -> None:
    rows = [
        {"reader1": ["tax"], "reader2": ["tax"], "mine": ["tax"]},
        {"reader1": [], "reader2": ["food"], "mine": []},
    ]
    result = topic_scores.score(rows, lambda row: row["mine"])
    assert result.right_document == (1.0, 0.5)
    assert result.found == 1.0
    assert result.wrong == 0


def test_nothing_to_score_is_an_error() -> None:
    with pytest.raises(ValueError, match="no documents"):
        topic_scores.score([], lambda row: row["mine"])


def test_the_evidence_is_whole() -> None:
    rows, order = topic_scores.load()
    assert len({row["id"] for row in rows}) == len(rows) == 960
    assert len(order) == 31
    for source in topic_scores.SOURCES:
        assert sum(row["source"] == source for row in rows) == 320
    for row in rows:
        named = {*row["reader1"], *row["reader2"], *row["sonnet"], *row["jev"]["yes"]}
        assert named <= set(order)


def test_the_last_test_as_the_research_doc_states_it() -> None:
    rows, order = topic_scores.load()
    last = [row for row in rows if row["round"] == 4]
    jev = topic_scores.score(
        last, lambda row: topic_scores.topics_from_jev(row["jev"], 0.86, order)
    )
    sonnet = topic_scores.score(last, lambda row: row["sonnet"])
    assert (jev.found_count, sonnet.found_count, jev.shared) == (497, 474, 657)


@pytest.mark.parametrize(
    ("cutoff", "wrong"), [(0.84, 108.5), (0.86, 91.5), (0.88, 82), (0.90, 69.5), (0.92, 63.5)]
)
def test_the_wrong_topics_as_the_research_doc_states_them(cutoff: float, wrong: float) -> None:
    rows, order = topic_scores.load()
    result = topic_scores.score(
        rows, lambda row: topic_scores.topics_from_jev(row["jev"], cutoff, order)
    )
    assert result.wrong == wrong


def test_the_chosen_cutoff_passes_in_each_source() -> None:
    rows, order = topic_scores.load()
    for source in topic_scores.SOURCES:
        part = [row for row in rows if row["source"] == source]
        assert topic_scores.score(
            part, lambda row: topic_scores.topics_from_jev(row["jev"], 0.90, order)
        ).passes()


def test_the_report_has_a_line_for_each_model_and_source(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert topic_scores.main(["--round", "4", "--cutoff", "0.9"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "360 documents"
    assert len(lines) == 1 + 2 * 4

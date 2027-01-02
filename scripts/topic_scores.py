#!/usr/bin/env python3
"""Count the scores of the law topics tests again from the saved answers.

`docs/research/law-topics/answers.jsonl` holds, for 960 documents, the topics that two readers
and Claude Sonnet gave, and every probability that Jev gave. This script turns Jev's
probabilities into topics at a cut-off and compares both models with the readers. It prints the
tables of `docs/research/law-topics.md`.

Usage:
    python3 scripts/topic_scores.py [--round N] [--cutoff C ...]

Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

EVIDENCE = Path(__file__).resolve().parent.parent / "docs/research/law-topics"
SOURCES = ("nl_bwb", "nl_op", "eu_cellar")
MOST_TOPICS = 3
CHOICE_WEIGHT = 2
CUTOFFS = (0.84, 0.86, 0.88, 0.90, 0.92)

type Row = dict[str, Any]


def topics_from_jev(answer: Row, cutoff: float, order: Sequence[str]) -> list[str]:
    """Jev's topics: its choice, then each topic whose evidence reaches the cut-off.

    The evidence is the probability of "yes" plus twice the topic's probability in the
    multiple-choice question, at most 1. `order` is the topic list, which settles ties.
    """
    yes, choice = answer["yes"], answer["p"]
    evidence = {t: min(1.0, yes.get(t, 0) + CHOICE_WEIGHT * choice.get(t, 0)) for t in order}
    first = [answer["choice"]] if answer["choice"] else []
    ranked = sorted(order, key=lambda t: (-evidence[t], -yes.get(t, 0), order.index(t)))
    rest = [t for t in ranked if evidence[t] >= cutoff - 1e-9 and t not in first]
    return (first + rest)[:MOST_TOPICS]


@dataclass(frozen=True, slots=True)
class Score:
    """What one model's topics are worth against the two readers."""

    right_document: tuple[float, float]
    right_topic: tuple[float, float]
    found: float
    found_count: int
    shared: int
    wrong: float
    """The topics given that a reader did not give, averaged over the two readers."""

    def passes(self) -> bool:
        return min(self.right_document) >= 0.95 and min(self.right_topic) >= 0.90


def score(rows: Iterable[Row], given: Callable[[Row], Sequence[str]]) -> Score:
    """Score the topics that `given` reads from each row."""
    documents = topics = shared = found = 0
    documents_right, topics_right = [0, 0], [0, 0]
    for row in rows:
        mine = set(given(row))
        readers = (set(row["reader1"]), set(row["reader2"]))
        documents += 1
        topics += len(mine)
        for n, reader in enumerate(readers):
            # No topic at all is right when the reader found none either.
            documents_right[n] += bool(mine & reader) or (not mine and not reader)
            topics_right[n] += len(mine & reader)
        both = readers[0] & readers[1]
        shared += len(both)
        found += len(both & mine)
    if not (documents and topics and shared):
        raise ValueError("no documents, topics or shared topics to score")
    return Score(
        right_document=(documents_right[0] / documents, documents_right[1] / documents),
        right_topic=(topics_right[0] / topics, topics_right[1] / topics),
        found=found / shared,
        found_count=found,
        shared=shared,
        wrong=topics - sum(topics_right) / 2,
    )


def load(folder: Path = EVIDENCE) -> tuple[list[Row], list[str]]:
    """The saved answers, and the topic ids in the order of the list."""
    lines = (folder / "answers.jsonl").read_text(encoding="utf-8").splitlines()
    topics = json.loads((folder / "topics.json").read_text(encoding="utf-8"))
    return [json.loads(line) for line in lines], list(topics)


def report(rows: Sequence[Row], order: Sequence[str], cutoffs: Sequence[float]) -> list[str]:
    """One line for each model, cut-off and source."""

    def jev_at(cutoff: float) -> Callable[[Row], Sequence[str]]:
        return lambda row: topics_from_jev(row["jev"], cutoff, order)

    models: list[tuple[str, Callable[[Row], Sequence[str]]]] = [
        ("Sonnet", lambda row: row["sonnet"]),
        *((f"Jev {cutoff:.2f}", jev_at(cutoff)) for cutoff in cutoffs),
    ]
    lines = []
    for name, given in models:
        for source in (*SOURCES, "all"):
            part = [row for row in rows if source in (row["source"], "all")]
            s = score(part, given)
            lines.append(
                f"{name:<9} {source:<10} documents {s.right_document[0]:.1%}/"
                f"{s.right_document[1]:.1%}  topics right {s.right_topic[0]:.1%}/"
                f"{s.right_topic[1]:.1%}  found {s.found:.1%} ({s.found_count}/{s.shared})"
                f"  wrong {s.wrong:.0f}"
                f"  {'passes' if s.passes() else 'fails'}"
            )
    return lines


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--round", type=int, choices=(2, 3, 4), help="only this round's documents")
    parser.add_argument("--cutoff", type=float, nargs="+", default=CUTOFFS, help="Jev's cut-offs")
    args = parser.parse_args(argv)
    rows, order = load()
    rows = [row for row in rows if args.round in (None, row["round"])]
    print(f"{len(rows)} documents")
    print("\n".join(report(rows, order, args.cutoff)))
    return 0


if __name__ == "__main__":
    sys.exit(main())

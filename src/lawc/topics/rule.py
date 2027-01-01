"""The rule that turns a model's probabilities into the topics of a document.

The model says how likely each topic is, and this rule decides what is likely enough. So another
cut-off needs no new question to the model. Why 0.90: docs/research/law-topics.md, section 5.
"""

from collections.abc import Mapping
from dataclasses import dataclass

from lawc.topics.model import TOPIC_IDS

CUTOFF = 0.90
MOST_TOPICS = 3
CHOICE_WEIGHT = 2
_ROUNDING = 1e-9
"""0.5 + 2 x 0.2 can come out just under 0.9."""


@dataclass(frozen=True, slots=True)
class Answer:
    """What the model said of one document."""

    yes: Mapping[str, float]
    """For each topic, how likely it is that the document is really about it."""
    choice: str | None
    """The one topic under which a reader would look, or None when no topic fits."""
    choices: Mapping[str, float]
    """For each topic, how likely it is to be that one."""


def topics_of(answer: Answer, cutoff: float = CUTOFF) -> tuple[str, ...]:
    """The topics of a document, the main one first. Empty when it has none."""
    evidence = {
        topic: min(1.0, answer.yes[topic] + CHOICE_WEIGHT * answer.choices[topic])
        for topic in TOPIC_IDS
    }
    # A stable sort: topics that are equally likely keep the order of the list.
    ranked = sorted(TOPIC_IDS, key=lambda topic: (-evidence[topic], -answer.yes[topic]))
    first = () if answer.choice is None else (answer.choice,)
    rest = tuple(
        topic
        for topic in ranked
        if evidence[topic] >= cutoff - _ROUNDING and topic != answer.choice
    )
    return (first + rest)[:MOST_TOPICS]

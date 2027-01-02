"""The class of a document: `legislation`, `regulator_rules`, `guidance` or `publication`.

It is not stored. `[classes]` in a source's `source.toml` gives it for each type of work, and for
a type that mixes two it names the label in the work's metadata that decides (`ClassByLabel`). So
a better rule holds for every document at once.

The rule is here twice, for a row in hand and as a condition in SQL. A test compares the two.
"""

from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import ColumnElement, and_, false, func, or_, select

from lawc.collectors.registry import RegisteredSource
from lawc.collectors.source_config import ClassByLabel, SourceConfig
from lawc.db.models import Source, Work
from lawc.vocabulary import DocumentClass


def class_of(
    config: SourceConfig, work_type: str, metadata: Mapping[str, Any]
) -> DocumentClass | None:
    """The class of a work of `work_type`. None for a type that `source.toml` does not know."""
    rule = config.classes.get(work_type)
    if not isinstance(rule, ClassByLabel):
        return rule
    label: Any = metadata
    for key in rule.label:
        label = label.get(key) if isinstance(label, Mapping) else None
    found = isinstance(label, str) and label.startswith(rule.starts_with)
    return rule.then if found else rule.otherwise


def has_class(sources: Iterable[RegisteredSource], wanted: DocumentClass) -> ColumnElement[bool]:
    """True for each row of `work` whose class is `wanted`. Works of any other source have none."""
    of_sources = [
        and_(
            Work.source_id == select(Source.id).where(Source.key == source.key).scalar_subquery(),
            condition,
        )
        for source in sources
        if (condition := _has_class(source.config, wanted)) is not None
    ]
    return or_(*of_sources) if of_sources else false()


def _has_class(config: SourceConfig, wanted: DocumentClass) -> ColumnElement[bool] | None:
    whole = [name for name, rule in config.classes.items() if rule is wanted]
    conditions: list[ColumnElement[bool]] = [Work.type.in_(whole)] if whole else []
    for name, rule in config.classes.items():
        if not isinstance(rule, ClassByLabel) or wanted not in (rule.then, rule.otherwise):
            continue
        of_type = Work.type == name
        if rule.then is not rule.otherwise:
            label = Work.source_metadata[rule.label]
            found = func.coalesce(
                and_(
                    func.jsonb_typeof(label) == "string",
                    label.astext.startswith(rule.starts_with, autoescape=True),
                ),
                false(),
            )
            of_type = and_(of_type, found if wanted is rule.then else ~found)
        conditions.append(of_type)
    return or_(*conditions) if conditions else None

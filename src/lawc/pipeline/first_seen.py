"""The versions of a source that publishes only its current text (`first_seen` of
`lawc.collectors.base.NormalizedExpression`).

Such a version has an id that follows from its content. So an id says which text a reading has,
and not which version it belongs to: a text that comes back (A, B, A) is a new version. Its id
gets a number, `A~2`. The time of the reading tells the two apart (`version_of`)."""

from collections.abc import Iterable, Sequence
from datetime import date, datetime
from typing import Any

from sqlalchemy import Row

from lawc.collectors.base import AGAIN, NormalizedExpression
from lawc.db.models import Expression

type Seen = Row[int, str | None, datetime, datetime, date, date | None, *tuple[Any, ...]]
SEEN = (
    Expression.id,
    Expression.native_id,
    Expression.observed_at,
    Expression.retrieved_at,
    Expression.valid_from,
    Expression.valid_to,
)
"""What `version_of` needs first of each version."""
OURS = ("native_id", "valid_from", "valid_to")
"""The fields of such a version that publishing sets. The reader does not know them."""
IN_ORDER = (Expression.observed_at, Expression.id)


def source_id(native_id: str) -> tuple[str, int]:
    """The id that the source's content has, and how often that content had come: `A~2` is
    `("A", 2)`, and `A` is `("A", 1)`."""
    own, mark, number = native_id.rpartition(AGAIN)
    return (own, int(number)) if mark and number.isdecimal() else (native_id, 1)


def has_content(native_id: str | None, own: str | None) -> bool:
    """Whether the version `native_id` has the content that the source calls `own`."""
    return native_id is not None and source_id(native_id)[0] == own


def next_id(own: str, taken: Iterable[str | None]) -> str:
    """The id of a new version with the content `own`, beside the versions that are there."""
    times = [source_id(name)[1] for name in taken if name is not None and has_content(name, own)]
    return f"{own}{AGAIN}{max(times) + 1}" if times else own


def version_of(versions: Sequence[Seen], expression: NormalizedExpression) -> Seen | None:
    """The version that a reading belongs to, of those in its language (`SEEN`, `IN_ORDER`); None
    when it is a new one.

    A reading can be published late. It then belongs to the version of its own time, or it is an
    outdated copy of the version that came after it or that was there before and after it.

    A version can have ended with none after it: the source then showed a text that was taken
    down. What it shows after that is new, also when it is the same text again."""
    at = expression.retrieved_at
    before = next((row for row in reversed(versions) if row.observed_at <= at), None)
    after = next((row for row in versions if row.observed_at > at), None)
    day = expression.valid_from
    gap = after is None or after.valid_from > day  # no version starts where `before` ended
    if before is not None and gap and before.valid_to is not None and before.valid_to <= day:
        before = None
    if before is not None and (
        has_content(before.native_id, expression.native_id) or before.retrieved_at > at
    ):
        return before
    if after is not None and has_content(after.native_id, expression.native_id):
        return after
    return None

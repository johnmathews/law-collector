"""Why a published document is not in the EU's list of a route (`lawc compare`, W64).

Pure functions on what CELLAR answered: the work's metadata, as discovery reads it, and its
standing (`sparql.standing_query`): the in-force marks and the consolidated versions that the
patterns of the scoped routes look at. The questions follow those patterns
(`sparql.CONSOLIDATED_IN_FORCE`, `sparql.ACTS_IN_FORCE`), so a work that passes them all
should be in the list, and its absence has no reason we know.
"""

from collections.abc import Mapping, Sequence

from lawc.collectors.eu_cellar.classify import ACT_CONSOLIDATED, NO_METADATA, classify
from lawc.collectors.eu_cellar.sparql import ACTS_IN_FORCE, CONSOLIDATED_IN_FORCE, ScopePart

LEGISLATION = "3"  # the CELEX sector of the acts in force
_YES = frozenset({"1", "true"})

Metadata = Mapping[str, Sequence[str]]


def on_part(part: ScopePart, work_type: str, metadata: Mapping[str, object]) -> bool:
    """Whether a published work is of the kind the part lists, from its stored type and
    metadata: only such a work can be missing from the part's list."""
    if part is CONSOLIDATED_IN_FORCE:
        return work_type == ACT_CONSOLIDATED
    if part is ACTS_IN_FORCE:
        celex = str(metadata.get("celex") or "")
        return metadata.get("sector") == LEGISLATION or celex.startswith(LEGISLATION)
    msg = f"the part {part.name} cannot be compared"
    raise ValueError(msg)


def why_gone(
    part: ScopePart, cellar_id: str, metadata: Metadata | None, standing: Metadata
) -> str | None:
    """The reason a work is not in the part's list, or None when nothing explains it."""
    if not metadata:
        return f"the EU does not know this work ({NO_METADATA})"
    if part is ACTS_IN_FORCE and LEGISLATION not in metadata.get("sector", ()):
        return f"it is not legislation (sector {LEGISLATION})"
    if reason := classify(cellar_id, metadata).skip_reason:
        return f"it gives no document ({reason})"
    if part is CONSOLIDATED_IN_FORCE:
        return _not_in_force("its base act", standing.get("base_in_force", ()))
    if reason := _not_in_force("it", standing.get("in_force", ())):
        return reason
    if versions := standing.get("consolidated_as"):
        return f"a consolidated version covers it: {max(versions)}"
    return None


def _not_in_force(what: str, marks: Sequence[str]) -> str | None:
    if not marks:
        return f"{what} has no in-force mark"
    return None if _YES & set(marks) else f"{what} is not in force"

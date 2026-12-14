"""Which collections of the repository nl_op collects, and how it names the rest.

`source.toml` accepts only the framework's keys, so the scope lives here. The M1 scope is
national (plan §1): the seven collections below. Municipal, provincial, water-board and
joint-arrangement gazettes (`gmb`, `prb`, `wsb`, `bgr`, F18) and the other national
series are skipped and counted (`metrics.SKIPPED`).
"""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Collection:
    """One collection: its code, its SRU `w.publicatienaam` and the work type it gives."""

    code: str
    publication_name: str
    work_type: str


IN_SCOPE: dict[str, Collection] = {
    c.code: c
    for c in (
        Collection("stb", "Staatsblad", "staatsblad"),
        Collection("stcrt", "Staatscourant", "staatscourant"),
        Collection("trb", "Tractatenblad", "tractatenblad"),
        Collection("kst", "Kamerstuk", "kamerstuk"),
        Collection("h-tk", "Handelingen", "handelingen"),
        Collection("ah-tk", "Kamervragen (Aanhangsel)", "aanhangsel"),
        Collection("kv-tk", "Kamervragen zonder antwoord", "kamervragen"),
    )
}
"""The collections collected, by code."""

DECENTRALISED = frozenset({"gmb", "prb", "wsb", "bgr"})
"""Municipal, provincial, water-board and joint-arrangement gazettes: out of scope (F18)."""

OTHER_NATIONAL = frozenset(
    {
        "blg",
        "ag",
        "ag-tk",
        "ag-ek",
        "ah",
        "ah-ek",
        "h",
        "h-ek",
        "kv",
        "kv-ek",
        "nds",
        "nds-tk",
        "nds-ek",
    }
)
"""National collections seen in the repository and left out of M1's scope."""

OTHER = "other"
DECENTRALISED_REASON = "decentralised_collection"
OUT_OF_SCOPE_REASON = "out_of_scope_collection"
NO_XML_REASON = "no_xml"


def skip_reason(code: str) -> str | None:
    """Why discovery skips a collection, or None when it is collected."""
    if code in IN_SCOPE:
        return None
    return DECENTRALISED_REASON if code in DECENTRALISED else OUT_OF_SCOPE_REASON


def metric_label(code: str) -> str:
    """The `collection` label for a code: the code when it is known, else `other`.

    Known codes are a fixed list, so a source that invents collections cannot grow the
    metric's label set.
    """
    known = code in IN_SCOPE or code in DECENTRALISED or code in OTHER_NATIONAL
    return code if known else OTHER

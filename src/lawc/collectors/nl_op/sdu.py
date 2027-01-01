"""The pre-2009 SDU markup: a Staatscourant article or a Staatsblad issue. Pure.

Before the officiële-publicaties XML of 2009, SDU marked up the gazettes in its own
vocabulary, with short element names. Files of that time resurface whenever their record
is modified (docs/sources/nl-op.md §4). Two roots are read:

- `<stcart>`, a Staatscourant article: `metadata`, a front matter `frontm` (the issue in
  `stcgeg`, the ministry in `chapeau/mincodes`, the `titel`) and a `body` of paragraphs
  `al`, headings `tuskop` and blank lines `witreg`;
- `<staatsbl>`, a Staatsblad issue: `metadata`, the masthead `kop`, a `frontm` (the issue
  in `stb`, the `intitule` and the `aanhef`), a `body` of articles (`art`, and `wart`, an
  article that amends other acts) with their `lid` members, and a back matter `backm`
  (closing formula `slotform`, signature `ondertek`, issue line `uitgifte`, history note,
  annexes and the explanatory note), with CALS tables.

These are the old names of the vocabulary the parser already reads, so
`to_publication_body` renames the few that differ (`art` and `wart` to `artikel`, the
inline `soort` and `grslag`), leaves out the masthead and the issue data, and the
parser's own builder makes the provisions: each article is a unit, the text around them
is `tekst-<n>` blocks. A `witreg` (an empty element) gives no line. Each root has its own
schema name in `source.toml`, `op-sdu/<root>/<dtd version>` (`SCHEMAS`): the files
declare no schema, but name their DTD version in `frontm/versie`, and only the one seen
is read (`VERSIONS`).
"""

from typing import TYPE_CHECKING
from xml.etree.ElementTree import Element

if TYPE_CHECKING:
    from collections.abc import Mapping

STCART = "stcart"
STAATSBL = "staatsbl"
VERSIONS: "Mapping[str, str]" = {
    STCART: "1.5",
    STAATSBL: "axml_1.8",
}
"""The one DTD version read of each root, from `frontm/versie/@dtd` (runs 21 and 25). Another
version may name other elements (an article not called `art` would become a text block),
so it is not named or read."""
SCHEMAS: "Mapping[str, str]" = {
    root: f"op-sdu/{root}/{version}" for root, version in VERSIONS.items()
}
"""The schema name of each SDU root and version: what `schema_version` tallies and `parse`
gives."""
COLLECTIONS: "Mapping[str, str]" = {
    STCART: "stcrt",
    STAATSBL: "stb",
}
"""The one collection each SDU root belongs to: in any other, the root is not named or read."""

RENAMES: "Mapping[str, str]" = {
    # Units: an article, and an article that amends other acts (wijzigingsartikel).
    "art": "artikel",
    "wart": "artikel",
    # Inline: these continue a line (`<soort>Besluit</soort> van 13 juli 2006, ...`).
    "soort": "nadruk",
    "grslag": "extref",
}
# Directly under the root: the metadata pointer and the Staatsblad masthead.
_ROOT_LEFT_OUT = frozenset({"metadata", "kop"})
# Anywhere: the DTD version, the issue data, and the issue line's date parts, which repeat
# the line itself (`uitgifte-regel`).
_LEFT_OUT = frozenset(
    {"versie", "artcode", "stcgeg", "ordernr", "stb", "uitdag", "uitmaand", "uitjaar"}
)


def is_sdu(root: Element) -> bool:
    return root.tag in SCHEMAS


def _converted(element: Element, *, left_out: frozenset[str]) -> Element:
    copy = Element(RENAMES.get(element.tag, element.tag))
    copy.text, copy.tail = element.text, element.tail
    for child in element:
        if not isinstance(child.tag, str):
            continue
        if child.tag in left_out:
            # Keep the text after a left-out element, so no words run together.
            if len(copy):
                copy[-1].tail = (copy[-1].tail or "") + (child.tail or "")
            else:
                copy.text = (copy.text or "") + (child.tail or "")
            continue
        copy.append(_converted(child, left_out=_LEFT_OUT))
    return copy


def to_publication_body(root: Element) -> Element:
    """An SDU file's text as a body in the `officiele-publicatie` vocabulary: the front
    matter, body and back matter in document order, without the masthead or issue data."""
    body = _converted(root, left_out=_ROOT_LEFT_OUT | _LEFT_OUT)
    body.tag = "body"
    return body

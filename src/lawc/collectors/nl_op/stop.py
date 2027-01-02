"""STOP publications: the Staatscourant as the LVBB delivers it. Pure.

A publication made through the LVBB, the national facility for publishing under the
Omgevingswet and for ministerial regulations, reaches the repository in STOP (Standaard
Officiële Publicaties), not in the `officiele-publicatie` format. The root
`<OfficielePublicatie schemaversie="…">` (namespace `lvbb/stop/uitlevering`) holds IMOP
metadata and, in the `stop/imop/tekst` namespace, an `<OfficielePublicatie>` with the text:
a masthead (`Bladaanduiding`) and a `Kennisgeving`, a `BesluitKlassiek`, a
`BesluitCompact` or the like. A `BesluitKlassiek` wraps the decision's parts in a
`RegelingKlassiek`; a `BesluitCompact` holds them directly (`RegelingOpschrift`, `Aanhef`,
`Lichaam`, `Sluiting`, then `WijzigBijlage` and `Motivering`). The renaming does not
depend on the text model, so both read the same way. What an annex (`WijzigBijlage`)
gives depends on its content: free text (`RegelingVrijetekst`) stays in the block after
the closing, while a regulation with articles turns each `Artikel` into a unit between
the decision's own articles and the motivation, `artikel@<position>` where its number
repeats one already taken.

The text elements correspond to the `officiele-publicatie` ones (`Artikel` to `artikel`,
`Al` to `al`, `Noot` to `noot`...), so `to_publication_body` renames them and the
parser's provision builder does the rest (docs/sources/nl-op.md §5). Elements without a
counterpart keep their STOP name: they render as lines, like any block, and none of them
is a unit.

**The schema name** records both layers, `stop-uitlevering/<delivery>/<text model>`: the
delivery's `schemaversie`, then the text's root element (the first child of the gazette
after the masthead) with its own `schemaversie` when it carries one, as
`stop-uitlevering/1.2.0/Kennisgeving-1.3.0` or `stop-uitlevering/1.2.0/BesluitKlassiek`
(run 3's `BesluitKlassiek` declares no version, nor does the `BesluitCompact` of W39). A
missing layer is `<none>`. So a new delivery version, a new text-model version and a new
text model are each drift.

**Marked changes** (renvooi): a delivery can show a change in place. `VerwijderdeTekst` and
`NieuweTekst` are removed and new words; `wijzigactie` says the same of a whole element
(`verwijder`, `voegtoe`). Both stay in the text, between signs (`marks`, W87). The innermost
mark counts: a new list can hold words that were removed. `nieuweContainer` and
`verwijderContainer` are about a frame around text that stays, so they mark nothing. Any other
value is refused, and so are new words inside a removed element, which would say two things.
"""

import re
from typing import TYPE_CHECKING
from xml.etree.ElementTree import Element

from lawc.collectors.base import ParseError
from lawc.collectors.nl_bwb._xml import read_xml
from lawc.collectors.nl_op import marks

if TYPE_CHECKING:
    from collections.abc import Mapping

DELIVERY_NS = "https://standaarden.overheid.nl/lvbb/stop/uitlevering/"
TEXT_NS = "https://standaarden.overheid.nl/stop/imop/tekst/"
ROOT = f"{{{DELIVERY_NS}}}OfficielePublicatie"
TEXT = f"{{{TEXT_NS}}}OfficielePublicatie"
SCHEMA = "stop-uitlevering"
"""The first part of a STOP publication's `schema_version` (see above)."""
NONE = "<none>"
"""A layer that declares no version or is missing: never in `source.toml`, so drift."""
_ROOT_TAG = re.compile(rb"<OfficielePublicatie\b[^>]*>")
WORDS = {"VerwijderdeTekst": marks.REMOVED, "NieuweTekst": marks.NEW}
"""Elements around words; they continue a line."""
ACTIONS = {
    "verwijder": marks.REMOVED,
    "voegtoe": marks.NEW,
    "nieuweContainer": None,
    "verwijderContainer": None,
}
"""`wijzigactie` -> the kind of the element's text; None when its text stays as it is."""
SECTIONS = {"Verwijder": marks.REMOVED, "VoegToe": marks.NEW}
"""A whole section that the act removes or adds. Nothing inside it has a mark of its own, and the
official print crosses it out or underlines it in full, but for `SECTION_INTRO`."""
SECTION_INTRO = frozenset({"Nummer", "Wat"})
"""The act's own words before the section: its letter, and what happens to the section."""

# STOP name -> the `officiele-publicatie` name the provision builder knows.
RENAMES: "Mapping[str, str]" = {
    # Units: an article, and an article that amends another regulation.
    "Artikel": "artikel",
    "WijzigArtikel": "artikel",
    # Headings and numbers.
    "Kop": "kop",
    "Label": "label",
    "Nummer": "nr",
    "Opschrift": "titel",
    "LidNummer": "lidnr",
    "LiNummer": "li.nr",
    "NootNummer": "noot.nr",
    # Blocks.
    "Al": "al",
    "Lid": "lid",
    "Lijst": "lijst",
    "Li": "li",
    "Noot": "noot",
    # Inline: these continue a line.
    "i": "nadruk",
    "b": "nadruk",
    "strong": "nadruk",
    "u": "nadruk",
    "strike": "nadruk",
    "ExtRef": "extref",
    "IntRef": "intref",
    "IntIoRef": "intref",
    "ExtIoRef": "extref",
    "Contact": "extref",
}
MASTHEAD = "Bladaanduiding"
"""The masthead ("Staatscourant", "Officiële uitgave..."), left out as the `officiele-
publicatie` masthead `kop` is."""


def is_stop(root: Element) -> bool:
    return root.tag == ROOT


def declared_version(body: bytes, head: int) -> str | None:
    """The schema name of a STOP delivery; None when the first `head` bytes hold no STOP
    delivery's root. The text model sits after the metadata, past any fixed sniff
    window, so a delivery is read whole: one parse, as `parse` does after it."""
    tag = _ROOT_TAG.search(body[:head])
    if tag is None or DELIVERY_NS.encode() not in tag.group(0):
        return None
    try:
        root = read_xml(body, "STOP delivery")
    except ParseError:
        return f"{SCHEMA}/{NONE}/{NONE}"
    return schema_name(root)


def schema_name(root: Element) -> str:
    """`stop-uitlevering/<delivery version>/<text model>[-<its version>]`."""
    model = _text_model(root)
    if model is None:
        text = NONE
    else:
        version = _version(model)
        text = _local(model.tag) + (f"-{version}" if version else "")
    return f"{SCHEMA}/{_version(root) or NONE}/{text}"


def _version(element: Element) -> str | None:
    value = element.get("schemaversie", "").strip()
    return value or None


def _gazette(root: Element) -> Element | None:
    """The gazette element (`Staatscourant`) under the text root, if any."""
    text = root.find(TEXT)
    children = [] if text is None else [child for child in text if isinstance(child.tag, str)]
    return children[0] if children else None


def _text_model(root: Element) -> Element | None:
    gazette = _gazette(root)
    if gazette is None:
        return None
    models = [c for c in gazette if isinstance(c.tag, str) and _local(c.tag) != MASTHEAD]
    return models[0] if models else None


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _kind(element: Element, outer: str, identifier: str) -> str:
    """Whether the element's text is removed, new or plain, inside text of kind `outer`."""
    name = _local(element.tag)
    action = element.get("wijzigactie")
    if action is not None and action not in ACTIONS:
        known = ", ".join(ACTIONS)
        msg = f"{identifier}: <{name} wijzigactie={action!r}> is not known ({known})"
        raise ParseError(msg)
    return _inside(outer, WORDS.get(name) or ACTIONS.get(action or "") or outer, name, identifier)


def _kind_inside(element: Element, child: Element, kind: str, identifier: str) -> str:
    """The kind of the text around `child`, in an element whose own text is of `kind`."""
    name = _local(element.tag)
    section = SECTIONS.get(name)
    if section is None or _local(child.tag) in SECTION_INTRO:
        return kind
    return _inside(kind, section, name, identifier)


def _inside(outer: str, kind: str, name: str, identifier: str) -> str:
    if kind == marks.NEW and outer == marks.REMOVED:
        msg = f"{identifier}: <{name}> marks new text inside removed text"
        raise ParseError(msg)
    return kind


def _has_marks(element: Element, outer: str, identifier: str) -> bool:
    """Whether any text under the element is removed or new. Checks every mark on the way."""
    kind = _kind(element, outer, identifier)
    found = kind != marks.PLAIN and bool(element.text and element.text.strip())
    for child in _children(element):
        found = (
            _has_marks(child, _kind_inside(element, child, kind, identifier), identifier) or found
        )
        found = found or (kind != marks.PLAIN and bool(child.tail and child.tail.strip()))
    return found


def _children(element: Element) -> list[Element]:
    return [c for c in element if isinstance(c.tag, str) and _local(c.tag) != MASTHEAD]


def _renamed(element: Element, outer: str | None, identifier: str) -> Element:
    """A copy with the names the provision builder knows. `outer` is the kind of the text
    around the element, or None in a publication without marks, whose text gets no tags."""
    name = _local(element.tag)
    copy = Element("nadruk" if name in WORDS else RENAMES.get(name, name))
    copy.attrib.update(element.attrib)
    kind = None if outer is None else _kind(element, outer, identifier)
    copy.text = element.text if kind is None else marks.tagged(element.text, kind)
    copy.tail = element.tail if outer is None else marks.tagged(element.tail, outer)
    copy.extend(
        _renamed(child, kind and _kind_inside(element, child, kind, identifier), identifier)
        for child in _children(element)
    )
    return copy


def to_publication_body(root: Element, identifier: str) -> tuple[Element, bool]:
    """The text of a STOP delivery as a body in the `officiele-publicatie` vocabulary, and
    whether it marks removed or new text, in which case its text has the tags of `marks`.
    ParseError when the delivery holds no text, or marks that cannot be read for sure."""
    gazette = _gazette(root)
    if gazette is None:
        msg = f"{identifier}: the STOP delivery has no text (no <tekst:OfficielePublicatie> body)"
        raise ParseError(msg)
    marked = _has_marks(gazette, marks.PLAIN, identifier)
    if marked:
        marks.refuse_tags("".join(gazette.itertext()))
    return _renamed(gazette, marks.PLAIN if marked else None, identifier), marked

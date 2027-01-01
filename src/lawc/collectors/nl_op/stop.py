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

**Renvooi** (`VerwijderdeTekst`, `NieuweTekst`: deleted and inserted words shown in place)
is refused. Read as plain text, the deleted words would sit beside the new ones and the
provision would say something the regulation does not; no sample has been read yet. The
same holds for whole elements: an element with `wijzigactie` other than `voegtoe`
(inserted, so its text is current) is refused, `verwijder` (removed) above all.
"""

import re
from typing import TYPE_CHECKING
from xml.etree.ElementTree import Element

from lawc.collectors.base import ParseError
from lawc.collectors.nl_bwb._xml import read_xml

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
RENVOOI = frozenset({"VerwijderdeTekst", "NieuweTekst"})
INSERTED = "voegtoe"
"""The one `wijzigactie` read: an inserted element, whose text is current."""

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


def _renamed(element: Element, identifier: str) -> Element:
    name = _local(element.tag)
    if name in RENVOOI:
        msg = (
            f"{identifier}: renvooi text (<{name}>) is not read yet: as plain text the deleted "
            "and the inserted words would run together"
        )
        raise ParseError(msg)
    action = element.get("wijzigactie")
    if action is not None and action != INSERTED:
        msg = (
            f"{identifier}: <{name} wijzigactie={action!r}> is not read yet: only inserted "
            f"elements ({INSERTED!r}) are; a removed one would read as current text"
        )
        raise ParseError(msg)
    copy = Element(RENAMES.get(name, name))
    copy.text, copy.tail = element.text, element.tail
    copy.extend(
        _renamed(child, identifier)
        for child in element
        if isinstance(child.tag, str) and _local(child.tag) != MASTHEAD
    )
    return copy


def to_publication_body(root: Element, identifier: str) -> Element:
    """The text of a STOP delivery as a body in the `officiele-publicatie` vocabulary.
    ParseError when the delivery holds no text, or renvooi."""
    gazette = _gazette(root)
    if gazette is None:
        msg = f"{identifier}: the STOP delivery has no text (no <tekst:OfficielePublicatie> body)"
        raise ParseError(msg)
    return _renamed(gazette, identifier)

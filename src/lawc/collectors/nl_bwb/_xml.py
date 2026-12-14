"""Reading the BWB's XML safely with the standard library.

Every BWB file (toestand, manifest, event file, SRU page) is plain XML without a document
type declaration. `read_xml` refuses any file that declares one before parsing it, so no
entity is ever expanded (no "billion laughs") and no external entity is ever resolved;
expat does not fetch external entities anyway. A file that is not well-formed is a
`ParseError` naming what was being read.
"""

import re
import xml.etree.ElementTree as ET

from lawc.collectors.base import ParseError

_DOCTYPE = re.compile(rb"<!(DOCTYPE|ENTITY)", re.IGNORECASE)


def read_xml(body: bytes, what: str) -> ET.Element:
    """The root element of `body`, or ParseError. `what` names the file in messages."""
    if _DOCTYPE.search(body):
        msg = (
            f"refusing the {what}: it has a DOCTYPE or ENTITY declaration, which BWB XML "
            "never has (an HTML page, or entity expansion)"
        )
        raise ParseError(msg)
    try:
        return ET.fromstring(body)  # noqa: S314 - no DOCTYPE, so no entities to expand
    except ET.ParseError as error:
        msg = f"the {what} is not well-formed XML: {error}"
        raise ParseError(msg) from error


def plain_text(element: ET.Element, *, exclude: frozenset[str] = frozenset()) -> str:
    """The element's text with whitespace collapsed, leaving out subtrees tagged `exclude`."""
    parts: list[str] = []

    def walk(node: ET.Element) -> None:
        parts.append(node.text or "")
        for child in node:
            if child.tag not in exclude:
                walk(child)
            parts.append(child.tail or "")

    walk(element)
    return " ".join("".join(parts).split())

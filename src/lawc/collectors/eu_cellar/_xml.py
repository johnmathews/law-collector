"""Reading CELLAR's XML safely with the standard library.

The feed, Formex files and SPARQL answers never declare a document type. CELLAR's XHTML
starts with a plain `<!DOCTYPE html PUBLIC ... "xhtml-strict.dtd">`, which `read_xml`
removes when the caller allows it. An internal subset (`[...]`) or an ENTITY declaration
is always refused before parsing, so no entity is ever expanded and none is resolved.
A file that is not well-formed is a `ParseError` naming what was being read.

These checks read bytes, the parser characters. So a file with a NUL byte is refused first:
XML text never holds one, and every character of UTF-16 markup does. Any other encoding the
parser takes writes markup as ASCII does, so the checks see what the parser sees (W50).

A tree costs about 900 bytes an element, whatever the file's size, so a file of more than
`MAX_ELEMENTS` is a `ParseError` before any tree is built: on 2026-12-26 an XHTML page of
1.55 million elements (130 MB of table cells) had a backfill OOM-killed at 1 GiB (W47).
"""

import re
import xml.etree.ElementTree as ET
from collections.abc import Callable

from lawc.collectors.base import ParseError

_ENTITY = re.compile(rb"<!ENTITY", re.IGNORECASE)
_DOCTYPE = re.compile(rb"<!DOCTYPE[^>\[]*>", re.IGNORECASE)
_ANY_DOCTYPE = re.compile(rb"<!DOCTYPE", re.IGNORECASE)
MAX_ELEMENTS = 450_000
"""About 470 MB at the peak of parsing; docs/sources/eu-cellar.md §5 has the measurements."""


def count_elements(body: bytes) -> int:
    """About how many elements a file holds, from its tags alone. Comments, declarations
    and a `<` in CDATA count too."""
    return body.count(b"<") - body.count(b"</")


def check_elements(elements: int, what: str) -> None:
    """Refuse more than `MAX_ELEMENTS`, before a tree is built."""
    if elements > MAX_ELEMENTS:
        msg = f"the {what} holds about {elements:,} elements, more than {MAX_ELEMENTS:,}"
        raise ParseError(msg)


def _tree(body: bytes) -> ET.Element:
    return ET.fromstring(body)  # noqa: S314 - no DOCTYPE or ENTITY, so nothing to expand


def read_xml(
    body: bytes,
    what: str,
    *,
    allow_doctype: bool = False,
    build: Callable[[bytes], ET.Element] = _tree,
) -> ET.Element:
    """The root element of `body`, or ParseError. `what` names the file in messages, and
    `build` makes the tree once the file has passed the checks."""
    check_elements(count_elements(body), what)
    if b"\0" in body:
        msg = f"refusing the {what}: it holds a NUL byte, so it is not UTF-8 text"
        raise ParseError(msg)
    if _ENTITY.search(body):
        msg = f"refusing the {what}: it declares an ENTITY (entity expansion)"
        raise ParseError(msg)
    if allow_doctype:
        body = _DOCTYPE.sub(b"", body, count=1)
    if _ANY_DOCTYPE.search(body):
        msg = f"refusing the {what}: it has a DOCTYPE declaration, which it never has"
        raise ParseError(msg)
    try:
        return build(body)
    except ET.ParseError as error:
        msg = f"the {what} is not well-formed XML: {error}"
        raise ParseError(msg) from error


def local(tag: str) -> str:
    """The tag without its namespace."""
    return tag.rpartition("}")[2]

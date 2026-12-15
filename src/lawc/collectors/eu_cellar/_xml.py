"""Reading CELLAR's XML safely with the standard library.

The feed, Formex files and SPARQL answers never declare a document type. CELLAR's XHTML
starts with a plain `<!DOCTYPE html PUBLIC ... "xhtml-strict.dtd">`, which `read_xml`
removes when the caller allows it. An internal subset (`[...]`) or an ENTITY declaration
is always refused before parsing, so no entity is ever expanded and none is resolved.
A file that is not well-formed is a `ParseError` naming what was being read.
"""

import re
import xml.etree.ElementTree as ET

from lawc.collectors.base import ParseError

_ENTITY = re.compile(rb"<!ENTITY", re.IGNORECASE)
_DOCTYPE = re.compile(rb"<!DOCTYPE[^>\[]*>", re.IGNORECASE)
_ANY_DOCTYPE = re.compile(rb"<!DOCTYPE", re.IGNORECASE)


def read_xml(body: bytes, what: str, *, allow_doctype: bool = False) -> ET.Element:
    """The root element of `body`, or ParseError. `what` names the file in messages."""
    if _ENTITY.search(body):
        msg = f"refusing the {what}: it declares an ENTITY (entity expansion)"
        raise ParseError(msg)
    if allow_doctype:
        body = _DOCTYPE.sub(b"", body, count=1)
    if _ANY_DOCTYPE.search(body):
        msg = f"refusing the {what}: it has a DOCTYPE declaration, which it never has"
        raise ParseError(msg)
    try:
        return ET.fromstring(body)  # noqa: S314 - no DOCTYPE or ENTITY, so nothing to expand
    except ET.ParseError as error:
        msg = f"the {what} is not well-formed XML: {error}"
        raise ParseError(msg) from error


def local(tag: str) -> str:
    """The tag without its namespace."""
    return tag.rpartition("}")[2]

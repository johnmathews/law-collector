"""Formex 4, as CELLAR serves it: a ZIP of a descriptor and the act's XML files.

`read_formex` opens the ZIP as a `FormexZip`, which keeps it within bounds (members,
compression method, and for the XML members their size, each and in all, and how far each
expands) and reads
only the XML members, in chunks, counting what they unpack, so a hostile or broken
archive is a `ParseError` before it can exhaust memory. It reads the descriptor
(`*.doc.xml` or `*.doc.fmx.xml`) for the main file and the annex files in order, and
turns them into provisions with `text.Units`:

- `ARTICLE` gives `art_<n>` (n from the `IDENTIFIER` attribute, leading zeros dropped),
  with the subtitle `STI.ART` as its heading. An article inside a quotation (`QUOT.S`,
  the text an amending act inserts) is text of the article that quotes it.
- `CONSID` (a recital) gives `rct_<n>`, n from its `(1)`.
- an annex (`ANNEX` file, or `CONS.ANNEX` in a consolidation) gives `anx_<numeral>`.
- all other text (the title, citations, chapter titles, the final formula and
  signatures, the whole of a short notice) goes, in order, to one provision `txt`.

Metadata blocks (`BIB.INSTANCE`, `FAM.COMP`, `INFO.CONSLEG` and the like) are read for
facts, never as text.
"""

import io
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dataclasses import dataclass, field
from typing import ClassVar

from lawc.collectors.base import ParseError
from lawc.collectors.eu_cellar._xml import check_elements, count_elements, read_xml
from lawc.collectors.eu_cellar.text import Units, render, render_notes

ZIP_MAGIC = b"PK\x03\x04"
# The ZIP's bounds (docs/sources/eu-cellar.md §5). The largest archives seen, two
# consolidations in run 2 of 2026-12-16, hold 389 members (2 XML files and 387 TIFF
# images), unpack to 2.4 MB, have a largest member of 0.9 MB and deflate their XML 4 to
# 7 times. Each bound is far above that and far below what would exhaust a worker.
# The headers are checked first, as a cheap filter, but a header can lie, and zipfile's
# `read()` inflates up to 1 GiB before it truncates to the declared size. So members are
# read in chunks of `CHUNK`, and the bytes read are counted against the same bounds.
MAX_MEMBERS = 2_000
# W47 halved the first and quartered the second: 64 MiB of text in one member peaked at
# 1,026 MB, 32 MiB at 465 MB, and the most XML in an accepted ZIP is 5.2 MB.
MAX_MEMBER_SIZE = 32 * 1024 * 1024
MAX_UNCOMPRESSED = 64 * 1024 * 1024
MAX_RATIO = 100
MIN_RATIO_SIZE = 1024 * 1024  # a member up to this size is harmless whatever its ratio
# The members the parser reads (`BoundedZip.suffix`): here the descriptor and the act's XML
# files, in an XHTML ZIP the `.html` files (`xhtml.py`, W50). Only these are
# decompressed (`read` refuses any other), so only these are bounded in size and
# expansion. An image (`.fmx.tif`) can deflate far more than 100 times: W36 took images out
# of the expansion check and kept them in the size bounds. W47 took them out of those too:
# the sizes images declare had refused 47 files of 12 acts whose XML was at most 2 MB. The
# member count and the compression method are still checked for every member.
CHUNK = 64 * 1024
_METHODS = frozenset({zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED})  # what CELLAR uses
_READ_ERRORS = (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, RuntimeError)
_SCHEMA_ATTR = "{http://www.w3.org/2001/XMLSchema-instance}noNamespaceSchemaLocation"
_SCHEMA_FILE = re.compile(r"(formex-(\d+)[0-9.]*(?:-\d+)?)")
_ROMAN_OR_NUMBER = re.compile(r"^(?:[IVXLCDM]+|\d+[a-z]?)$")
_METADATA = frozenset(
    {
        "BIB.INSTANCE",
        "BIB.DATA",
        "BIB.DOC",
        "FAM.COMP",
        "INFO.CONSLEG",
        "INFO.PROD",
        "PUBLICATION.REF",
        "DOCUMENT.REF",
    }
)
_DESCRIPTOR_SUFFIXES = (".doc.xml", ".doc.fmx.xml")
_SKIPPED_SUFFIXES = (*_DESCRIPTOR_SUFFIXES, ".toc.fmx.xml", ".toc.xml")


@dataclass(slots=True)
class FormexText:
    """What the Formex files say: language, schema, title and provisions."""

    language: str | None
    schema_file: str | None
    family: str | None
    title: str | None
    units: Units
    consolidation: dict[str, str] = field(default_factory=dict)


class BoundedZip:
    """A ZIP opened within the bounds and read in counted chunks. A subclass says which
    members are read (`suffix`) and how messages name the ZIP and those members."""

    what: ClassVar[str]
    suffix: ClassVar[str]
    content: ClassVar[str]
    allow_doctype: ClassVar[bool] = False

    def __init__(self, body: bytes) -> None:
        try:
            self._zip = zipfile.ZipFile(io.BytesIO(body))
        except zipfile.BadZipFile as error:
            msg = f"the {self.what} ZIP cannot be read: {error}"
            raise ParseError(msg) from error
        infos = self._zip.infolist()
        if len(infos) > MAX_MEMBERS:
            msg = f"the {self.what} ZIP holds {len(infos)} members, more than {MAX_MEMBERS}"
            raise ParseError(msg)
        for info in infos:
            self._check_member(info)
        self.size = sum(info.file_size for info in infos if self._is_read(info.filename))
        """What the members that are read declare to unpack to, together: `read` gives no
        member more than it declares."""
        if self.size > MAX_UNCOMPRESSED:
            msg = (
                f"the {self.what} ZIP unpacks to {self.size} bytes of {self.content} in all, "
                f"more than {MAX_UNCOMPRESSED}"
            )
            raise ParseError(msg)
        self._unpacked = 0  # bytes read so far, across members
        self._elements = 0  # elements parsed so far, across members

    def names(self) -> list[str]:
        return self._zip.namelist()

    def read(self, name: str) -> bytes:
        """The member's bytes, read `CHUNK` at a time. More than it declares, than
        `MAX_MEMBER_SIZE`, or than `MAX_UNCOMPRESSED` across members is a ParseError, and
        so is a member without `suffix`: its expansion was never checked."""
        if not self._is_read(name):
            msg = (
                f"the {self.what} ZIP member {name} is not an {self.content} member; "
                "it is never read"
            )
            raise ParseError(msg)
        info = self._zip.getinfo(name)
        limit = min(info.file_size, MAX_MEMBER_SIZE)
        chunks: list[bytes] = []
        size = 0
        try:
            with self._zip.open(info) as member:
                while chunk := member.read(CHUNK):
                    size += len(chunk)
                    self._unpacked += len(chunk)
                    if size > limit:
                        msg = (
                            f"the {self.what} ZIP member {name} unpacks to more than {limit} bytes"
                        )
                        raise ParseError(msg)
                    if self._unpacked > MAX_UNCOMPRESSED:
                        msg = (
                            f"the {self.what} ZIP unpacks to more than {MAX_UNCOMPRESSED} bytes "
                            f"in all (reading {name})"
                        )
                        raise ParseError(msg)
                    chunks.append(chunk)
        except _READ_ERRORS as error:
            msg = f"the {self.what} ZIP member {name} cannot be read: {error}"
            raise ParseError(msg) from error
        return b"".join(chunks)

    def xml(self, name: str) -> ET.Element:
        """The member's tree. The element bound is on the ZIP, not on each file: the Formex
        act's tree is still held while its annexes are read."""
        body = self.read(name)
        self._elements += count_elements(body)
        check_elements(self._elements, f"{self.what} ZIP")
        return read_xml(body, f"{self.what} file {name}", allow_doctype=self.allow_doctype)

    def _is_read(self, name: str) -> bool:
        return name.lower().endswith(self.suffix)

    def _check_member(self, info: zipfile.ZipInfo) -> None:
        """One member's header within the method bound, and for a member the parser reads
        within the size and expansion bounds, or ParseError."""
        name, size = info.filename, info.file_size
        member = f"the {self.what} ZIP member {name}"
        if info.compress_type not in _METHODS:
            msg = (
                f"{member} is compressed with method {info.compress_type}; "
                "only stored (0) and deflated (8) are read"
            )
            raise ParseError(msg)
        if not self._is_read(name):
            return
        if size > MAX_MEMBER_SIZE:
            msg = f"{member} unpacks to {size} bytes, more than {MAX_MEMBER_SIZE}"
            raise ParseError(msg)
        if size > MIN_RATIO_SIZE and size > MAX_RATIO * max(info.compress_size, 1):
            msg = (
                f"{member} expands {size // max(info.compress_size, 1)} times "
                f"({info.compress_size} to {size} bytes), more than {MAX_RATIO}"
            )
            raise ParseError(msg)


class FormexZip(BoundedZip):
    """A Formex ZIP: its XML members are read."""

    what = "Formex"
    suffix = ".xml"
    content = "XML"


def _document_files(archive: FormexZip) -> list[str]:
    """The main file, then the annex files, as the descriptor lists them."""
    names = [n for n in archive.names() if n.endswith(".xml")]
    descriptors = [n for n in names if n.endswith(_DESCRIPTOR_SUFFIXES)]
    files: list[str] = []
    if descriptors:
        descriptor = archive.xml(descriptors[0])
        for tag in ("DOC.MAIN.PUB", "DOC.SUB.PUB"):
            for part in descriptor.iter(tag):
                for ref in part.iter("REF.PHYS"):
                    name = ref.get("FILE")
                    if name and ref.get("TYPE", "DOC.XML") == "DOC.XML" and name in names:
                        files.append(name)
    if not files:
        files = sorted(n for n in names if not n.endswith(_SKIPPED_SUFFIXES))
    if not files:
        msg = "the ZIP holds no Formex document (only a descriptor or no XML at all)"
        raise ParseError(msg)
    return files


def schema_of(root: ET.Element) -> tuple[str | None, str | None]:
    """(schema file, family) from `xsi:noNamespaceSchemaLocation`: (`formex-06.02.3-20250123`,
    `formex-06`)."""
    match = _SCHEMA_FILE.search(root.get(_SCHEMA_ATTR, ""))
    if match is None:
        return None, None
    return match.group(1), f"formex-{match.group(2)}"


def declared_family(body: bytes) -> str | None:
    """The schema family the main Formex file declares, or None when there is none."""
    try:
        archive = FormexZip(body)
        return schema_of(archive.xml(_document_files(archive)[0]))[1]
    except ParseError:
        return None


def read_formex(body: bytes) -> FormexText:
    """Read a Formex ZIP into its language, schema, title and provisions."""
    archive = FormexZip(body)
    files = _document_files(archive)
    main = archive.xml(files[0])
    schema_file, family = schema_of(main)
    language = _first_text(main, "LG.DOC")
    units = Units()
    title_element = next((e for e in main.iter("TITLE") if not _inside_metadata(main, e)), None)
    title = " ".join(render(title_element)) if title_element is not None else None
    _walk(main, units)
    for position, name in enumerate(files[1:], start=1):
        _annex(archive.xml(name), units, position)
    consolidation: dict[str, str] = {}
    info = main.find("INFO.CONSLEG")
    if info is not None:
        for attribute, key in (("START.DATE", "start"), ("END.DATE", "end")):
            if value := info.get(attribute):
                consolidation[key] = value
    return FormexText(language, schema_file, family, title or None, units, consolidation)


def _first_text(root: ET.Element, tag: str) -> str | None:
    for element in root.iter(tag):
        if element.text and element.text.strip():
            return element.text.strip()
    return None


def _inside_metadata(root: ET.Element, target: ET.Element) -> bool:
    for block in root.iter():
        if block.tag in _METADATA and any(e is target for e in block.iter()):
            return True
    return False


def _has_units(element: ET.Element) -> bool:
    """Whether a unit starts inside `element` (not inside a quotation)."""
    for child in element:
        if child.tag in ("ARTICLE", "CONSID", "CONS.ANNEX", "ANNEX"):
            return True
        if child.tag != "QUOT.S" and child.tag not in _METADATA and _has_units(child):
            return True
    return False


def _walk(element: ET.Element, units: Units) -> None:
    """Units for the articles, recitals and annexes; everything else to `txt`."""
    for child in element:
        if child.tag in _METADATA:
            continue
        if child.tag == "ARTICLE":
            _article(child, units)
        elif child.tag == "CONSID":
            lines, notes = render_notes(child)
            number = _recital_number(child)
            units.add("rct", number, None, lines, notes)
        elif child.tag in ("CONS.ANNEX", "ANNEX"):
            _annex(child, units, units.count("anx") + 1)
        elif _has_units(child):
            if child.text and child.text.strip():
                units.text([child.text.strip()], [])
            _walk(child, units)
        else:
            lines, notes = render_notes(child)
            units.text(lines, notes)


def _article(element: ET.Element, units: Units) -> None:
    identifier = (element.get("IDENTIFIER") or "").strip().lstrip("0")
    heading_element = element.find("STI.ART")
    heading = " ".join(render(heading_element)) if heading_element is not None else None
    if not identifier:
        label = element.find("TI.ART")
        tokens = " ".join(render(label)).split() if label is not None else []
        identifier = tokens[-1] if tokens else ""
    body = [child for child in element if child.tag not in ("TI.ART", "STI.ART")]
    lines: list[str] = []
    notes: list[str] = []
    for child in body:
        child_lines, child_notes = render_notes(child)
        lines += child_lines
        notes += child_notes
    units.add("art", identifier or None, heading or None, lines, notes)


def _recital_number(element: ET.Element) -> str | None:
    number = element.find(".//NO.P")
    if number is None or not number.text:
        return None
    return number.text.strip().strip("()").strip() or None


def _annex(element: ET.Element, units: Units, position: int) -> None:
    title_element = element.find("TITLE")
    if title_element is None:
        title_element = next(element.iter("TITLE"), None)
    title_lines = render(title_element) if title_element is not None else []
    numeral = title_lines[0].split()[-1] if title_lines and title_lines[0].split() else ""
    number = numeral if _ROMAN_OR_NUMBER.match(numeral) else str(position)
    lines: list[str] = []
    notes: list[str] = []
    for child in element:
        if child is title_element or child.tag in _METADATA:
            continue
        child_lines, child_notes = render_notes(child)
        lines += child_lines
        notes += child_notes
    heading = " ".join(title_lines) or None
    units.add("anx", number, heading, lines, notes)

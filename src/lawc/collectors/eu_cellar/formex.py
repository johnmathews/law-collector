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

A file can include another: `<INCL.ELEMENT FILEREF="...xml"/>` stands where its text
belongs, most often the new annex an amending act quotes. That text is read there, as part
of the provision that includes it (W57). One that stands alone between the blocks, outside
any provision, can hold provisions of its own. Every text file of the ZIP is read exactly once;
one that would be read twice, or that nothing lists or includes, is a `ParseError`, so no
text is ever dropped without a trace.

Metadata blocks (`BIB.INSTANCE`, `FAM.COMP`, `INFO.CONSLEG` and the like) are read for
facts, never as text.

In some of CELLAR's ZIPs the names are on the wrong files (W56). So the start of each XML
member is compared with its name first. When they do not match, the files are chosen by
what they hold, whatever their names, and anything that leaves a doubt is a `ParseError`.
The descriptor is never read as text.
"""

import io
import logging
import posixpath
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from typing import ClassVar

from lawc.collectors.base import ParseError
from lawc.collectors.eu_cellar._xml import check_elements, count_elements, local, read_xml
from lawc.collectors.eu_cellar.changes import (
    CAME,
    CUT,
    DELETED,
    MAX_REMARKS,
    WENT,
    Acts,
    full_celex,
    has_deletions,
    read_in_force,
)
from lawc.collectors.eu_cellar.formulas import FORMULAS
from lawc.collectors.eu_cellar.text import (
    INLINE,
    METADATA,
    Life,
    Units,
    has_loose_text,
    render,
    render_notes,
)

log = logging.getLogger("lawc.collectors.eu_cellar")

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
_READ_ERRORS = (
    zipfile.BadZipFile,
    zlib.error,
    EOFError,
    NotImplementedError,
    RuntimeError,
    UnicodeDecodeError,  # a member's own header names it in bytes that are not UTF-8
)
_SCHEMA_ATTR = "{http://www.w3.org/2001/XMLSchema-instance}noNamespaceSchemaLocation"
_SCHEMA_FILE = re.compile(r"(formex-(\d+)[0-9.]*(?:-\d+)?)")
_ROMAN_OR_NUMBER = re.compile(r"^(?:[IVXLCDM]+|\d+[a-z]?)$")
_DESCRIPTOR_SUFFIXES = (".doc.xml", ".doc.fmx.xml")
_CONTENTS_SUFFIXES = (".toc.fmx.xml", ".toc.xml")
_SKIPPED_SUFFIXES = (*_DESCRIPTOR_SUFFIXES, *_CONTENTS_SUFFIXES)
# What a member is, from its first bytes: a TIFF picture, or the name of its root element.
HEAD = 4096
_DESCRIPTOR = "DOC"
_CONTENTS = "PUBLICATION"  # the table of contents of an OJ issue
_ANNEX = "ANNEX"
_NO_TEXT = frozenset({_DESCRIPTOR, _CONTENTS})
_PACKING_LIST = "REQUEST"  # names the files of an old consolidation's ZIP; never listed itself
_PICTURE = "a TIFF picture"
_TIFF_MAGIC = (b"II*\x00", b"MM\x00*")
_ROOT = re.compile(
    rb"(?:\xef\xbb\xbf)?+"
    rb"(?:\s++|<\?(?:(?!\?>).)*+\?>|<!--(?:(?!-->).)*+-->|<!DOCTYPE[^>\[]*+>)*+"
    rb"<([A-Za-z_][\w.-]*+)",
    re.DOTALL,
)
_INSTANCE = re.compile(rb"<BIB\.INSTANCE>(.*?)</BIB\.INSTANCE>", re.DOTALL)
_OWN_NUMBER = re.compile(rb"<NO\.SEQ>([^<]*)</NO\.SEQ>")
_NUMBER = re.compile(r"[0-9]{1,9}(?:\.[0-9]{1,9})*")

_INCLUDE = "INCL.ELEMENT"
MAX_INCLUDE_DEPTH = 20
"""How deep files may include each other. The deepest seen is 4 (2026-12-28)."""

type Number = tuple[int, ...]
"""An act's or annex's place in its OJ issue: `0018.0002` is annex 2 of act 18."""


@dataclass(slots=True)
class FormexText:
    """What the Formex files say: language, schema, title and provisions."""

    language: str | None
    schema_file: str | None
    family: str | None
    title: str | None
    units: Units
    consolidation: dict[str, str] = field(default_factory=dict)
    remarks: list[str] = field(default_factory=list)
    """What the reader decided and a person should look at."""

    @property
    def deleted(self) -> dict[str, str]:
        """The articles, recitals and annexes that are gone, by path, and the act that
        deleted each: its CELEX number."""
        return {path: full_celex(act) for path, act in self.units.deleted().items()}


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
            self._check_method(info)
        self._look()
        for info in infos:
            if self._is_read(info.filename):
                self._check_size(info)
        self.size = self._check_total()
        """What the members that are read declare to unpack to, together: `read` gives no
        member more than it declares."""
        self._unpacked = 0  # bytes read so far, across members
        self._elements = 0  # elements parsed so far, across members

    def _check_total(self) -> int:
        size = sum(i.file_size for i in self._zip.infolist() if self._is_read(i.filename))
        if size > MAX_UNCOMPRESSED:
            msg = (
                f"the {self.what} ZIP unpacks to {size} bytes of {self.content} in all, "
                f"more than {MAX_UNCOMPRESSED}"
            )
            raise ParseError(msg)
        return size

    def _look(self) -> None:
        """For a subclass that looks into the members before their sizes are checked."""

    def names(self) -> list[str]:
        return self._zip.namelist()

    def head(self, name: str) -> bytes:
        """The member's first `HEAD` bytes, whatever its name, or nothing when they cannot be
        read. No more than that is inflated, so a head is outside the size bounds."""
        try:
            with self._zip.open(name) as member:
                return member.read(HEAD)
        except _READ_ERRORS:
            return b""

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
        return self._tree(body, f"{self.what} file {name}")

    def _tree(self, body: bytes, what: str) -> ET.Element:
        return read_xml(body, what, allow_doctype=self.allow_doctype)

    def _is_read(self, name: str) -> bool:
        return name.lower().endswith(self.suffix)

    def _check_method(self, info: zipfile.ZipInfo) -> None:
        if info.compress_type not in _METHODS:
            msg = (
                f"the {self.what} ZIP member {info.filename} is compressed with method "
                f"{info.compress_type}; only stored (0) and deflated (8) are read"
            )
            raise ParseError(msg)

    def _check_size(self, info: zipfile.ZipInfo) -> None:
        """A member the parser reads: its header within the size and expansion bounds."""
        size = info.file_size
        member = f"the {self.what} ZIP member {info.filename}"
        if size > MAX_MEMBER_SIZE:
            msg = f"{member} unpacks to {size} bytes, more than {MAX_MEMBER_SIZE}"
            raise ParseError(msg)
        if size > MIN_RATIO_SIZE and size > MAX_RATIO * max(info.compress_size, 1):
            msg = (
                f"{member} expands {size // max(info.compress_size, 1)} times "
                f"({info.compress_size} to {size} bytes), more than {MAX_RATIO}"
            )
            raise ParseError(msg)


def _kind(head: bytes) -> str | None:
    """What a member is by its first bytes: a picture, its root element, or not known."""
    if head.startswith(_TIFF_MAGIC):
        return _PICTURE
    root = _ROOT.match(head)
    return root.group(1).decode() if root else None


def _number(text: str | None) -> Number | None:
    number = (text or "").strip()
    return tuple(int(p) for p in number.split(".")) if _NUMBER.fullmatch(number) else None


def _check_one_each(names: list[str]) -> None:
    if twice := sorted(name for name, count in Counter(names).items() if count > 1):
        msg = f"the Formex ZIP holds two files named {twice[0]}"
        raise ParseError(msg)


class FormexZip(BoundedZip):
    """A Formex ZIP: its XML members are read. A picture under an `.xml` name is not one."""

    what = "Formex"
    suffix = ".xml"
    content = "XML"

    def __init__(self, body: bytes) -> None:
        self._kinds: dict[str, str | None] = {}
        self._by_file_name: dict[str, str] = {}  # those with a file name of their own
        self._chosen: frozenset[str] | None = None
        # The texts that the sheet does not list, by their own numbers, if names are wrong.
        self._numbered: dict[Number, str] = {}
        self._texts: list[str] | None = None  # and all of them, whatever their names
        self._file_names: frozenset[str] = frozenset()  # those of all members, if names are wrong
        self._read: set[str] = set()  # the texts read so far
        self.missing: list[str] = []
        """The files the ZIP's own files name but that it does not hold."""
        self.remarks: list[str] = []
        """What a person should look at in the changes of the text (`changes.py`)."""
        self.remarked = 0  # how many there are; `remarks` has the first
        super().__init__(body)

    def _tree(self, body: bytes, what: str) -> ET.Element:
        """Without what a later act deleted (`changes.py`)."""
        if has_deletions(body):
            return read_xml(body, what, build=self._in_force)
        return super()._tree(body, what)

    def _in_force(self, body: bytes) -> ET.Element:
        root, remarks, remarked = read_in_force(body)
        self.remarks += remarks[: MAX_REMARKS - len(self.remarks)]
        self.remarked += remarked
        return root

    def _look(self) -> None:
        names = [name for name in self.names() if super(FormexZip, self)._is_read(name)]
        _check_one_each(names)
        self._kinds = {name: _kind(self.head(name)) for name in sorted(names)}
        by_file_name: dict[str, list[str]] = {}
        for name in names:
            by_file_name.setdefault(posixpath.basename(name), []).append(name)
        if list(self._kinds.values()).count(_DESCRIPTOR) > 1:
            return  # the file can be one of the other act
        self._by_file_name = {
            file: found[0] for file, found in by_file_name.items() if not found[1:]
        }

    def _is_read(self, name: str) -> bool:
        if self._chosen is not None:
            return name in self._chosen
        return super()._is_read(name) and self._kinds.get(name) != _PICTURE

    def misnamed(self) -> str | None:
        """Why the names are on the wrong files, or None. A member whose start says nothing
        is no reason: it is read, and refused, under the name it has."""
        for name, kind in self._kinds.items():
            if name.endswith(_DESCRIPTOR_SUFFIXES):
                right = kind == _DESCRIPTOR
            elif name.endswith(_CONTENTS_SUFFIXES):
                right = kind == _CONTENTS
            else:
                right = kind not in _NO_TEXT and kind != _PICTURE
            if kind is not None and not right:
                return f"{name} is {kind if kind == _PICTURE else f'a {kind} file'}"
        return None

    def resolve(self, given: str, by: str) -> str | None:
        """The member that the file `by` calls `given`: its name in the ZIP, or in the
        folder of `by`, or else the only one of that name in any folder: some ZIPs have a
        folder for every file. None when there is none, or when it could be another act's."""
        for name in (given, posixpath.join(posixpath.dirname(by), given)):
            if name in self._kinds:
                return name
        return self._by_file_name.get(given)

    def text(self, name: str, depth: int = 0) -> ET.Element:
        """The tree of a file that is read as text, with the files it includes in their
        places: never a descriptor or a table of contents, and no file twice."""
        if name in self._read:
            msg = f"the Formex ZIP's files give {name} more than once"
            raise ParseError(msg)
        if depth > MAX_INCLUDE_DEPTH:
            msg = f"the Formex ZIP's files include each other more than {MAX_INCLUDE_DEPTH} deep"
            raise ParseError(msg)
        self._read.add(name)
        root = self.xml(name)
        if local(root.tag) in _NO_TEXT:
            msg = (
                f"the Formex file {name} is a {local(root.tag)} file, which holds no text of an act"
            )
            raise ParseError(msg)
        includes = [
            e for e in _includes(root) if e.get("FILEREF", "").lower().endswith(self.suffix)
        ]
        for place, element in enumerate(includes, start=1):  # without the pictures
            given = element.get("FILEREF", "")
            wrong = self._chosen is not None
            included = self._by_place(name, place, given) if wrong else self.resolve(given, name)
            if included is None:
                self.missing.append(given)
                continue
            tree = self.text(included, depth + 1)
            for block in [child for child in tree if child.tag in METADATA]:
                tree.remove(block)
            element.append(tree)
        return root

    def _by_place(self, name: str, place: int, given: str) -> str:
        """The file that stands at this place among those that `name` includes, when names are on
        the wrong files: the third in annex 2 of act 18 has the number `0018.0002.0003`. A name
        that is on no file at all is of one that is not there, so the next numbers are others."""
        if posixpath.basename(given) not in self._file_names:
            msg = (
                "the Formex ZIP's names are on the wrong files, and it holds no file of the name "
                f"{given} that {name} includes"
            )
            raise ParseError(msg)
        number = self.own_number(name)
        # Of an act the next numbers are its annexes, so what an act includes is not known.
        annex = number is not None and len(number) > 1
        included = self._numbered.get((*number, place)) if number and annex else None
        if included is None:
            msg = (
                "the Formex ZIP's names are on the wrong files, and none of them has the number "
                f"of file {place} that {name} includes, or its sheet lists that one by itself"
            )
            raise ParseError(msg)
        return included

    def number_texts(
        self, names: Sequence[str], listed: Sequence[Number | None]
    ) -> dict[Number, str] | None:
        """The texts by the numbers they give themselves, or None when one has none or two have
        the same. From here on they decide which file another one includes: never one that the
        sheet lists, which is a text of its own."""
        numbered = {number: name for name in names if (number := self.own_number(name))}
        if len(numbered) != len(names):
            return None
        self._numbered = {n: name for n, name in numbered.items() if n not in listed}
        return numbered

    def is_read(self, name: str) -> bool:
        """Whether `text` has read the file."""
        return name in self._read

    def check_all_read(self, act: str) -> None:
        """Refuse a ZIP with a text that was not read. A ZIP can hold several acts of an OJ
        issue, each with its own descriptor: texts numbered as another act's are left out,
        also when that act's descriptor is not there (32012D0826)."""
        if self._texts is not None:  # no name is a reason to leave one out
            by_name = []
            left = [name for name in self._texts if name not in self._read]
        else:
            by_name = list(self._kinds.items())
            left = []
        left += [
            name
            for name, kind in by_name
            if self._is_read(name)
            and name not in self._read
            and kind not in (*_NO_TEXT, _PACKING_LIST)
            and not name.endswith(_SKIPPED_SUFFIXES)
        ]
        number = self.own_number(act)
        if left and number and list(self._kinds.values()).count(_DESCRIPTOR) > 1:
            others = {n for n in left if (own := self.own_number(n)) and own[0] != number[0]}
            log.info("the Formex ZIP of %s also holds %d files of other acts", act, len(others))
            left = [name for name in left if name not in others]
        if left:
            files = "1 text file" if len(left) == 1 else f"{len(left)} text files"
            msg = f"the Formex ZIP holds {files} that nothing lists or includes ({left[0]})"
            raise ParseError(msg)

    def kind(self, name: str) -> str | None:
        return self._kinds.get(name)

    def own_number(self, name: str) -> Number | None:
        """The number an act or annex file gives itself. A consolidation gives none."""
        instance = _INSTANCE.search(self.head(name))
        own = _OWN_NUMBER.search(instance.group(1)) if instance else None
        return _number(own.group(1).decode(errors="replace")) if own else None

    def choose(self) -> tuple[list[str], list[str]]:
        """The descriptors and the texts among all members, by what they hold. From here on
        only these are read, whatever their names, within the same bounds."""
        names = self.names()
        _check_one_each(names)
        kinds = {name: _kind(self.head(name)) for name in names}
        for name, kind in kinds.items():
            if kind is None:
                msg = f"the Formex ZIP member {name} is neither XML nor a TIFF picture"
                raise ParseError(msg)
        descriptors = [name for name, kind in kinds.items() if kind == _DESCRIPTOR]
        texts = [n for n, kind in kinds.items() if kind not in _NO_TEXT and kind != _PICTURE]
        self._chosen, self._texts = frozenset((*descriptors, *texts)), texts
        self._file_names = frozenset(map(posixpath.basename, names))
        self._unpacked = self._elements = 0  # what was read by name is read again
        self._read.clear()
        self.missing.clear()
        for name in sorted(self._chosen):
            self._check_size(self._zip.getinfo(name))
        self.size = self._check_total()
        return descriptors, texts


def _includes(element: ET.Element) -> Iterator[ET.Element]:
    """The includes that stand in the text: the metadata names the same files again."""
    for child in element:
        if child.tag == _INCLUDE:
            yield child
        elif child.tag not in METADATA:
            yield from _includes(child)


_PARTS = ("DOC.MAIN.PUB", "DOC.SUB.PUB")


def _listed(descriptor: ET.Element) -> list[tuple[Number | None, str]]:
    """(number, file name) of the act and then its annexes, as the descriptor lists them. An
    appendix can be listed inside its annex: it follows that annex, under its own number."""

    def files(part: ET.Element) -> Iterator[ET.Element]:
        for child in part:
            if child.tag == "REF.PHYS":
                yield child
            elif child.tag not in _PARTS:
                yield from files(child)

    return [
        (_number(part.get("NO.SEQ")), name)
        for tag in _PARTS
        for part in descriptor.iter(tag)
        for ref in files(part)
        if (name := ref.get("FILE")) and ref.get("TYPE", "DOC.XML") == "DOC.XML"
    ]


def _by_number(
    archive: FormexZip, listed: list[tuple[Number | None, str]], texts: list[str]
) -> list[str] | None:
    """The texts that the descriptor lists, in its order, or None unless each has a number of its
    own there. One that is not listed must have the number of a file that an annex includes; that
    the annex does include it is seen when all are read (`check_all_read`)."""
    numbers = [number for number, _ in listed]
    own = archive.number_texts(texts, numbers)
    if own is None or len(set(numbers)) != len(numbers):
        return None
    if any(number not in own for number in numbers):
        return None
    if any(len(number) < 3 or number[:-1] not in own for number in own.keys() - set(numbers)):
        return None
    return [own[number] for number in numbers if number is not None]


def _open(archive: FormexZip) -> tuple[ET.Element, list[str]]:
    """The act's tree, and the names of the act's file and its annex files in order."""
    if (why := archive.misnamed()) is None:
        files, why = _files_by_name(archive)
    # Seen at its start, before it is read: the files that it includes have wrong names as well.
    if why is None and archive.kind(files[0]) == _ANNEX:
        why = f"{files[0]}, listed as the act, is an ANNEX file"
    if why is None:
        act = archive.text(files[0])
        if local(act.tag) == _ANNEX:
            msg = f"{files[0]}, listed as the act, is an ANNEX file, and its start does not show it"
            raise ParseError(msg)
        return act, files
    descriptor, files = _files_by_content(archive, why)
    act = archive.text(files[0])
    _check_same_act(descriptor, act)
    return act, files


def _files_by_name(archive: FormexZip) -> tuple[list[str], str | None]:
    """The main file, then the annex files, as the descriptor lists them. Or why the names
    are of no use: without the act's file, an annex would be read as the act."""
    names = [n for n in archive.names() if n.endswith(".xml")]
    descriptors = [n for n in names if n.endswith(_DESCRIPTOR_SUFFIXES)]
    files: list[str] = []
    if descriptors:
        sheet = descriptors[0]
        listed = [name for _, name in _listed(archive.xml(sheet))]
        found = [archive.resolve(name, sheet) for name in listed]
        if found and found[0] is None:
            return [], f"{listed[0]}, listed as the act, is not in the ZIP"
        files = [name for name in found if name is not None]
        pairs = zip(listed, found, strict=True)
        archive.missing += [given for given, name in pairs if name is None]
    if not files:
        files = sorted(n for n in names if not n.endswith(_SKIPPED_SUFFIXES))
    if not files:
        msg = "the ZIP holds no Formex document (only a descriptor or no XML at all)"
        raise ParseError(msg)
    return files, None


def _files_by_content(archive: FormexZip, why: str) -> tuple[ET.Element, list[str]]:
    """The descriptor's tree and the files in its order, for a ZIP whose names are on the
    wrong files (W56). A guess could publish the wrong text, so any doubt is refused."""
    names_wrong = f"the Formex ZIP's names are on the wrong files ({why})"
    descriptors, texts = archive.choose()
    if len(descriptors) != 1:
        msg = f"{names_wrong}, and it holds {len(descriptors)} description sheets"
        raise ParseError(msg)
    descriptor = archive.xml(descriptors[0])
    listed = _listed(descriptor)
    if len(listed) > len(texts) or not texts or not listed:
        msg = f"{names_wrong}; its sheet lists {len(listed)} texts and it holds {len(texts)}"
        raise ParseError(msg)
    if len(texts) > 1:
        ordered = _by_number(archive, listed, texts)
        if ordered is None:
            msg = f"{names_wrong}, and the order of its {len(texts)} texts is not known"
            raise ParseError(msg)
        texts = ordered
    return descriptor, texts


def _check_same_act(descriptor: ET.Element, act: ET.Element) -> None:
    """What the descriptor and the act both say of the act must agree: its number in the
    issue, its language and its CELEX number."""
    main = descriptor.find(".//DOC.MAIN.PUB")
    if main is None:
        return
    for what, sheet, own in (
        ("number", _number(main.get("NO.SEQ")), _number(act.findtext("BIB.INSTANCE/NO.SEQ"))),
        ("language", _first_text(main, "LG.DOC"), _first_text(act, "LG.DOC")),
        ("CELEX number", _first_text(main, "NO.CELEX"), _first_text(act, "NO.CELEX")),
    ):
        if sheet and own and sheet != own:
            msg = f"the Formex ZIP's sheet and its act differ in {what}: {sheet}, {own}"
            raise ParseError(msg)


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
        return schema_of(_open(FormexZip(body))[0])[1]
    except ParseError:
        return None


def read_formex(body: bytes) -> FormexText:
    """Read a Formex ZIP into its language, schema, title and provisions."""
    archive = FormexZip(body)
    main, files = _open(archive)
    schema_file, family = schema_of(main)
    language = _first_text(main, "LG.DOC")
    units = Units(Acts(main, language).line)
    title_element = next(_own_titles(main), None)
    title = " ".join(render(title_element)) if title_element is not None else None
    _walk(main, units, _Inside())
    # A file that is listed and was included by one before it has had its place.
    annexes = (name for name in files[1:] if not archive.is_read(name))
    for position, name in enumerate(annexes, start=1):
        _annex(archive.text(name), units, position)
    archive.check_all_read(files[0])
    if archive.missing:
        log.warning(
            "the Formex ZIP of %s does not hold %d files it names: %s",
            files[0],
            len(archive.missing),
            ", ".join(archive.missing[:5]),
        )
    consolidation: dict[str, str] = {}
    info = main.find("INFO.CONSLEG")
    if info is not None:
        for attribute, key in (("START.DATE", "start"), ("END.DATE", "end")):
            if value := info.get(attribute):
                consolidation[key] = value
    remarks = list(archive.remarks)
    if more := archive.remarked - len(remarks):
        remarks.append(f"a corrigendum in a deletion: {more} more")
    return FormexText(language, schema_file, family, title or None, units, consolidation, remarks)


def _own_titles(root: ET.Element) -> Iterator[ET.Element]:
    """The `TITLE` elements of the file itself, in document order, without those in its metadata.
    That of a file it includes is text: a replacement annex says the number it has in the act it
    goes into."""
    for child in root:
        if child.tag in METADATA:
            continue
        if child.tag == "TITLE":
            yield child
        if child.tag != _INCLUDE:
            yield from _own_titles(child)


def _first_text(root: ET.Element, tag: str) -> str | None:
    for element in root.iter(tag):
        if element.text and element.text.strip():
            return element.text.strip()
    return None


_UNITS = frozenset({"ARTICLE", "CONSID", "CONS.ANNEX", "ANNEX"})
_IN_A_SENTENCE = INLINE | FORMULAS
_INSIDE_AN_ACT = frozenset(
    {"ENACTING.TERMS", "DIVISION", "PREAMBLE", "GR.CONSID", "CONTENTS", "GR.SEQ", "FINAL"}
)
"""What only divides an act, annex or protocol: its articles are numbered on through it."""


def _life(element: ET.Element, place: ET.Element) -> Life:
    came, went = int(element.get(CAME, "0")), element.get(WENT)
    if went is None:
        return Life(place, came)
    return Life(place, min(came, int(went)), int(went))  # its number can be corrected later


class _Inside:
    """Whether a unit starts inside an element. Every element is looked at once and the
    answer kept, so the time follows the size of the file, however deep it goes."""

    def __init__(self) -> None:
        self._known: dict[tuple[ET.Element, bool], bool] = {}

    def has_units(self, element: ET.Element, *, loose: bool) -> bool:
        """Not counting those inside a quotation. An included file with loose text beside it,
        here or further out (`loose`), is part of that text and starts none; one that stands
        alone between the blocks does, as if its text stood in this file."""
        key = (element, loose)
        if key not in self._known:
            self._known[key] = self._look(element, loose=loose or has_loose_text(element))
        return self._known[key]

    def _look(self, element: ET.Element, *, loose: bool) -> bool:
        for child in element:
            if child.tag in _UNITS:
                return True
            if child.tag == "QUOT.S" or child.tag in METADATA:
                continue
            if loose and child.tag == _INCLUDE:
                continue
            if self.has_units(child, loose=loose):
                return True
        return False


def _walk(
    element: ET.Element,
    units: Units,
    inside: _Inside,
    *,
    included: bool = False,
    loose: bool = False,
    place: ET.Element | None = None,
) -> None:
    """Units for the articles, recitals and annexes; everything else to `txt`, also the text
    between them. `loose` is that of `_Inside`; `place` is the act, annex or protocol."""
    included = included or element.tag == _INCLUDE
    if place is None or element.tag not in _INSIDE_AN_ACT:
        place = element
    loose = loose or has_loose_text(element)
    between = _Between(element.text, units)
    for child in element:
        if child.tag not in _UNITS and child.tag not in METADATA:
            part_of_text = loose and child.tag == _INCLUDE
            if part_of_text or not inside.has_units(child, loose=loose):
                between.append(child)
                continue
        between.end()
        if child.tag in METADATA:
            pass
        elif child.tag == "ARTICLE":
            _article(child, units, _life(child, place), included=included)
        elif child.tag == "CONSID" and (act := child.get(DELETED, child.get(CUT))) is not None:
            number, life = _recital_number(child), _life(child, place)
            units.delete("rct", number, act, included=included, life=life)
        elif child.tag == "CONSID":
            lines, notes = render_notes(child)
            number = _recital_number(child)
            life = _life(child, place)
            units.add("rct", number, None, lines, notes, included=included, life=life)
        elif child.tag in ("CONS.ANNEX", "ANNEX"):
            position = units.count("anx", included=included) + 1
            _annex(child, units, position, _life(child, place), included=included)
        else:
            _walk(child, units, inside, included=included, loose=loose, place=place)
        between = _Between(child.tail, units)
    between.end()


class _Between:
    """The text and the elements between two units. A sentence is read as a whole, with the
    words in bold and the formulas in it; every other element is read by itself."""

    def __init__(self, text: str | None, units: Units) -> None:
        self._units = units
        self._begin(text)

    def _begin(self, text: str | None) -> None:
        self._sentence = ET.Element("P")
        self._sentence.text = text

    def append(self, element: ET.Element) -> None:
        if element.tag in _IN_A_SENTENCE:
            self._sentence.append(element)
            return
        self.end()
        self._units.text(*render_notes(element))
        self._begin(element.tail)

    def end(self) -> None:
        self._units.text(*render_notes(self._sentence))


# A number in a label: figures or a Roman numeral, letters (`5a`, `2ab`, `9 A`), the numerals behind
# it (`bis`, `octiesquinquies`), and more numbers (`3 and 4`, `98 to 110`).
_NUMERAL = (
    r"(?:bis|ter|quater|quarter|quin(?:qu)?ies|quinter|sexies|septies|octies|nonies|novies"
    r"|\w{0,9}?(?:decies|vicies|tricies))"
)
_TO_THE_NEXT = r"(?:, ?| (?:and|und|en|et|to|tot en met|tot|t/m|bis|\u00e0) )"
# A letter apart from the number is part of it, unless a word follows: `Article 9 A new rule`.
# Nor does it belong to the number in `Article 5 - L'objet` and `Article 5 E-commerce`.
_LETTER = (
    rf"[^\W\d_]\b(?!(?!{_TO_THE_NEXT}\d| {_NUMERAL}\b) [^\W\d_]{{2}})"
    rf"(?!['\u2019]\w|-(?!{_NUMERAL}\b)\w)"
)
_ONE_NUMBER = (
    r"(?:\d+(?:[./]\d+)*|\bpremier\b|\b(?-i:[IVXLC]+)(?=\b|bis|ter|quater)(?!['\u2019]))"
    rf"(?:(?:er|[^\W\d_]{{1,2}})?{_NUMERAL}{{0,5}}\b)?"
    rf"(?:[ \u2013\u2014-]{{1,3}}(?:{_NUMERAL}{{1,5}}|premier)\b|[ -]{{1,3}}{_LETTER})*"
)
_NUMBER_OF_LABEL = re.compile(
    rf"{_ONE_NUMBER}(?:{_TO_THE_NEXT}{_ONE_NUMBER})*",
    re.ASCII | re.IGNORECASE,
)
_ONCE_MORE = re.compile(r"(?:\w )?arti[ck]\w{0,4}(?: \d\S*)?", re.IGNORECASE)


def _words_of_label(label: str) -> list[str]:
    """What an article's label says besides its number: `(new)` in `Article 7 (new)`. The whole
    label when it is a sentence around the number: `(Articles 98 to 110: free)`."""
    number = _NUMBER_OF_LABEL.search(label)
    if number is None:
        return []
    in_front = label[: number.start()]
    if sum(re.search(r"[^\W\d_]{2}", word) is not None for word in in_front.split()) > 1:
        return [label]
    rest = label[number.end() :].lstrip(" ,.:)-\N{EN DASH}\N{EM DASH}")
    if not re.search(r"[^\W\d_]{2}", rest) or _ONCE_MORE.fullmatch(rest):
        return []  # nothing, or the number once more: `4.Article 4`, `5 b artikla`
    return [label if in_front.startswith("(") else rest]


def _article(
    element: ET.Element, units: Units, life: Life | None = None, *, included: bool
) -> None:
    identifier = (element.get("IDENTIFIER") or "").strip().lstrip("0")
    label = element.find("TI.ART")
    if label is not None and any(len(include) for include in _includes(label)):
        msg = f"the label of an article includes a file ({identifier or 'no number'})"
        raise ParseError(msg)  # the label becomes the number: that text would be lost
    label_lines, notes = render_notes(label)
    heading_lines, heading_notes = render_notes(element.find("STI.ART"))
    notes += heading_notes
    heading = " ".join(heading_lines)
    if not identifier:
        tokens = " ".join(label_lines).split()
        identifier = tokens[-1] if tokens else ""
    if (act := element.get(DELETED)) is not None:
        units.delete("art", identifier or None, act, included=included, life=life)
        return
    body = [child for child in element if child.tag not in ("TI.ART", "STI.ART")]
    lines: list[str] = []
    for child in body:
        child_lines, child_notes = render_notes(child)
        lines += child_lines
        notes += child_notes
    words = _words_of_label(" ".join(label_lines))
    if (act := element.get(CUT)) is not None and not lines and not notes:
        heading = " ".join([*words, *heading_lines])  # in force, though nothing under it is
        units.delete(
            "art", identifier or None, act, heading=heading or None, included=included, life=life
        )
        return
    if words:
        if not (lines or notes or heading):  # an article without a text is no provision
            units.text(label_lines, [])
            return
        heading = " ".join([*words, *heading_lines])
    units.add(
        "art", identifier or None, heading or None, lines, notes, included=included, life=life
    )


def _recital_number(element: ET.Element) -> str | None:
    number = element.find(".//NO.P")
    if number is None or not number.text:
        return None
    return number.text.strip().strip("()").strip() or None


def _annex(
    element: ET.Element,
    units: Units,
    position: int,
    life: Life | None = None,
    *,
    included: bool = False,
) -> None:
    title_element = element.find("TITLE")
    if title_element is None:
        title_element = next(_own_titles(element), None)
    title_lines, title_notes = render_notes(title_element)
    numeral = title_lines[0].split()[-1] if title_lines and title_lines[0].split() else ""
    number = numeral if _ROMAN_OR_NUMBER.match(numeral) else str(position)
    if (act := element.get(DELETED)) is not None:
        units.delete("anx", number, act, included=included, life=life)
        return
    lines: list[str] = []
    # A title deeper in the annex is part of its text too, and its notes come with that.
    notes = title_notes if title_element in list(element) else []
    for child in element:
        if child is title_element or child.tag in METADATA:
            continue
        child_lines, child_notes = render_notes(child)
        lines += child_lines
        notes += child_notes
    heading = " ".join(title_lines) or None
    if (act := element.get(CUT)) is not None and not lines and not notes:
        units.delete("anx", number, act, heading=heading, included=included, life=life)
        return
    units.add("anx", number, heading, lines, notes, included=included, life=life)

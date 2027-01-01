"""Every text file of a Formex ZIP is read, once (W57).

A Formex file can include another: `<INCL.ELEMENT FILEREF="…xml"/>` stands where the other
file's text belongs. The reader skipped it, so the text was lost without a trace. It also
read an appendix twice when the sheet lists it inside its annex, and dropped the notes of
table cells. Three real ZIPs, byte-identical as CELLAR served them:

- `formex-included-annex-32021R1006-en.zip`: Delegated Regulation (EU) 2021/1006. Its annex
  is two quotation marks and an include; the certificate it replaces is the included file,
  with a note in a table cell.
- `formex-nested-appendix-32019D1317-en.zip`: Decision (EU) 2019/1317. The sheet lists the
  annex of a draft decision inside that draft.
- `formex-listed-and-included-31995D0308-en.zip`: Decision 95/308/EC. The convention is
  listed in the sheet and included by annex I, and has four annexes of its own.
"""

import io
import logging
import posixpath
import re
import sys
import zipfile
from collections import Counter
from collections.abc import Mapping
from itertools import product
from pathlib import Path
from xml.etree import ElementTree as ET
from xml.parsers import expat

import pytest

from lawc.collectors.base import NormalizedProvision, ParseError
from lawc.collectors.eu_cellar import _xml, formex
from lawc.collectors.eu_cellar.formex import FormexZip, declared_family, read_formex
from lawc.collectors.eu_cellar.text import METADATA, has_loose_text

RECORDED = Path(__file__).with_name("recorded")
FIXTURES = Path(formex.__file__).with_name("fixtures")
INCLUDED = (RECORDED / "formex-included-annex-32021R1006-en.zip").read_bytes()
NESTED = (RECORDED / "formex-nested-appendix-32019D1317-en.zip").read_bytes()
BOTH = (RECORDED / "formex-listed-and-included-31995D0308-en.zip").read_bytes()

SCHEMA = (
    'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
    'xsi:noNamespaceSchemaLocation="http://formex.publications.europa.eu/schema/'
    'formex-05.51-20130501.xd"'
)


def provisions(body: bytes) -> tuple[NormalizedProvision, ...]:
    return tuple(read_formex(body).units.provisions())


def texts(body: bytes) -> dict[str, str]:
    return {p.path: p.text for p in provisions(body)}


def zipped(files: Mapping[str, str | bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def include(name: str, kind: str = "FORMEX.DOC") -> str:
    return f'<INCL.ELEMENT FILEREF="{name}" TYPE="{kind}"/>'


def listed(tag: str, number: str, name: str, inside: str = "") -> str:
    return f'<{tag} NO.SEQ="{number}"><REF.PHYS FILE="{name}" TYPE="DOC.XML"/>{inside}</{tag}>'


def sheet(*parts: str) -> str:
    """A sheet that lists `act.xml` as act 1, and then `parts`."""
    main = listed("DOC.MAIN.PUB", "0001", "act.xml")
    return f"<DOC {SCHEMA}><FMX>{main}{''.join(parts)}</FMX></DOC>"


def head(number: str, *included: str) -> str:
    inclusions = f"<INCLUSIONS>{''.join(map(include, included))}</INCLUSIONS>" if included else ""
    return f"<BIB.INSTANCE><LG.DOC>EN</LG.DOC><NO.SEQ>{number}</NO.SEQ>{inclusions}</BIB.INSTANCE>"


def act(article: str = "In force.", *included: str, number: str = "0001") -> str:
    return (
        f"<ACT {SCHEMA}>{head(number, *included)}<ENACTING.TERMS>"
        f'<ARTICLE IDENTIFIER="001"><ALINEA>{article}</ALINEA></ARTICLE></ENACTING.TERMS></ACT>'
    )


def annex(number: str, text: str, *included: str, title: str = "ANNEX") -> str:
    heading = f"<TITLE><TI><P>{title}</P></TI></TITLE>" if title else ""
    return (
        f"<ANNEX {SCHEMA}>{head(number, *included)}{heading}"
        f"<CONTENTS><P>{text}</P></CONTENTS></ANNEX>"
    )


def _point(number: str, inside: str) -> str:
    return f"<NP><NO.P>{number}</NO.P>{inside}</NP>"


def _parag(number: str, inside: str = "") -> str:
    return f"<PARAG><NO.PARAG>{number}</NO.PARAG><ALINEA>{inside}</ALINEA></PARAG>"


def _quoted(inside: str) -> str:
    return f"<QUOT.S>{inside}</QUOT.S>"


def _dashes(*items: str) -> str:
    return f'<LIST TYPE="DASH">{"".join(f"<ITEM>{item}</ITEM>" for item in items)}</LIST>'


PICTURE = include("m.tif", "TIFF")
ANNEX_1 = listed("DOC.SUB.PUB", "0001.0001", "one.xml")


# --- the real ZIPs ---------------------------------------------------------------------- #


def test_an_included_annex_is_read_where_it_is_included() -> None:
    found = provisions(INCLUDED)
    assert [p.path for p in found][-1] == "anx_1"
    certificate = found[-1].text
    assert found[-1].heading == "ANNEX"
    assert len(certificate) > 4_000  # it was two quotation marks
    assert certificate.startswith("\u2018")
    assert "List of subcontractors carrying out an activity" in certificate
    # The closing mark stands after the included text, before the notes.
    assert re.search(r"Other information\n\u2019\nnote 1: ", certificate)


def test_an_appendix_listed_inside_its_annex_is_read_once() -> None:
    found = provisions(NESTED)
    assert [p.path for p in found if p.path.startswith("anx")] == ["anx_1", "anx_2"]
    assert sum("Arbitrators proposed" in p.text for p in found) == 1


def test_a_file_both_listed_and_included_is_read_where_it_is_included() -> None:
    found = texts(BOTH)
    assert [path for path in found if path.startswith("anx")] == [
        "anx_I",  # holds the convention
        "anx_I@2",  # the convention's own annexes I to IV
        "anx_II",
        "anx_III",
        "anx_IV",
        "anx_II@2",  # the decision's annex II
    ]
    assert "THE PARTIES TO THIS CONVENTION" in found["anx_I"]
    assert "Declaration by the Community" in provisions(BOTH)[-1].heading  # type: ignore[operator]


def _in_force(data: bytes) -> str:
    """The text of a file outside its metadata and outside the passages that an act deleted,
    read by another way than the reader's: from the stream, without a tree."""
    text: list[str] = []
    metadata: list[str] = []
    deletions: set[str] = set()

    def start(tag: str, _: dict[str, str]) -> None:
        if metadata or tag in METADATA:
            metadata.append(tag)

    def end(_: str) -> None:
        if metadata:
            metadata.pop()

    def words(piece: str) -> None:
        if not metadata and not deletions:
            text.append(piece)

    def mark(target: str, piece: str) -> None:
        if target == "CLG.MDFO" and 'ACTION="DELETED"' in piece:
            deletions.update(re.findall(r'\bID="([^"]*)"', piece))
        elif target == "CLG.MDFC":
            deletions.difference_update(re.findall(r'\bIDREF="([^"]*)"', piece))

    parser = expat.ParserCreate()
    parser.StartElementHandler, parser.EndElementHandler = start, end
    parser.CharacterDataHandler, parser.ProcessingInstructionHandler = words, mark
    parser.Parse(data, True)
    return "".join(text)


def _letters(text: str) -> str:
    return re.sub(r"[\W_]+", "", text)


FORMEX_ZIPS = sorted(
    path
    for folder in (RECORDED, FIXTURES)
    for path in folder.glob("*.zip")
    if zipfile.is_zipfile(path)
    and not formex.FormexZip(path.read_bytes()).names()[0].endswith("html")
)


@pytest.mark.parametrize("path", FORMEX_ZIPS, ids=lambda path: path.name)
def test_every_character_of_the_text_files_is_in_the_output_once(path: Path) -> None:
    body = path.read_bytes()
    source: Counter[str] = Counter()
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        for name in archive.namelist():
            data = archive.read(name)
            if formex._kind(data[: formex.HEAD]) in (None, "DOC", "PUBLICATION", formex._PICTURE):
                continue
            source.update(_letters(_in_force(data)))
    output: Counter[str] = Counter()
    deleted = formex.read_formex(body).deleted
    for provision in provisions(body):
        # The reader's own words: `note 1:` before a note, and the line of a deleted unit.
        text = re.sub(r"(?m)^note \d+: ", "", provision.text)
        if provision.path in deleted:
            text = ""
        output.update(_letters(text))
        if provision.heading and provision.heading != provision.text:
            output.update(_letters(provision.heading))
    # An article's own title ("Article 1") becomes its number and path.
    titles = sum(p.path.startswith("art") for p in provisions(body))
    missing = source - output
    assert sum(missing.values()) <= 14 * titles
    assert not output - source


# --- includes --------------------------------------------------------------------------- #


def test_an_include_in_an_article_is_text_of_that_article() -> None:
    body = zipped(
        {
            "a.doc.xml": sheet(),
            "act.xml": act(f"Replaced: <QUOT.S>{include('two.xml')}</QUOT.S> End.", "two.xml"),
            "two.xml": annex("0001.0001", "New words.", title="ANNEX III"),
        }
    )
    assert texts(body) == {"art_1": "Replaced:\nANNEX III\nNew words.\nEnd."}


def test_an_included_file_can_include_another() -> None:
    body = zipped(
        {
            "a.doc.xml": sheet(ANNEX_1),
            "act.xml": act(),
            "one.xml": annex("0001.0001", f"First. {include('two.xml')} Last.", "two.xml"),
            "two.xml": annex("0001.0001.0001", f"Second. {include('three.xml')}", title=""),
            "three.xml": annex("0001.0001.0001.0001", "Third.", title=""),
        }
    )
    assert texts(body)["anx_1"] == "First.\nSecond.\nThird.\nLast."


def test_an_included_files_metadata_is_not_text() -> None:
    body = zipped(
        {
            "a.doc.xml": sheet(ANNEX_1),
            "act.xml": act(),
            "one.xml": annex("0001.0001", include("two.xml"), "two.xml"),
            "two.xml": annex("0001.0001.0001", "Second.", title=""),
        }
    )
    assert texts(body)["anx_1"] == "Second."


def test_an_annex_without_a_title_does_not_take_that_of_a_file_it_includes() -> None:
    # The annex would then carry the number of the annex it replaces in another act.
    body = zipped(
        {
            "a.doc.xml": sheet(ANNEX_1),
            "act.xml": act(),
            "one.xml": annex("0001.0001", include("two.xml"), "two.xml", title=""),
            "two.xml": annex("0001.0001.0001", "New words.", title="ANNEX VII"),
        }
    )
    [_, found] = provisions(body)
    assert (found.path, found.heading, found.text) == ("anx_1", None, "ANNEX VII\nNew words.")


def test_a_file_listed_and_included_is_read_once() -> None:
    files = {
        "act.xml": act(),
        "one.xml": annex("0001.0001", f"First. {include('two.xml')}", "two.xml"),
        "two.xml": annex("0001.0002", "Second.", title=""),
    }
    two = listed("DOC.SUB.PUB", "0001.0002", "two.xml")
    found = texts(zipped({"a.doc.xml": sheet(ANNEX_1, two), **files}))
    assert found == {"art_1": "In force.", "anx_1": "First.\nSecond."}
    # Listed before the file that includes it: which place is right is a guess.
    with pytest.raises(ParseError, match=r"two\.xml more than once"):
        read_formex(zipped({"a.doc.xml": sheet(two, ANNEX_1), **files}))


def test_names_in_a_folder_are_found_from_the_file_that_gives_them() -> None:
    body = zipped(
        {
            "05/DOC_1/a.doc.xml": sheet(ANNEX_1),
            "05/DOC_1/act.xml": act(),
            "05/DOC_1/one.xml": annex("0001.0001", include("two.xml"), "two.xml"),
            "05/DOC_1/two.xml": annex("0001.0001.0001", "Second.", title=""),
        }
    )
    assert texts(body) == {"art_1": "In force.", "anx_1": "Second."}


def test_a_picture_that_is_included_is_no_text() -> None:
    body = zipped(
        {
            "a.doc.xml": sheet(ANNEX_1),
            "act.xml": act(),
            "one.xml": annex("0001.0001", f"Map: {include('map.tif', 'TIFF')}", title="ANNEX"),
            "map.tif": b"II*\x00" + bytes(100),
        }
    )
    assert texts(body)["anx_1"] == "Map:"


@pytest.mark.parametrize(
    ("one", "two"),
    [
        pytest.param(f"{include('two.xml')} {include('two.xml')}", "Second.", id="twice"),
        pytest.param(include("two.xml"), include("two.xml"), id="itself"),
        pytest.param(include("two.xml"), include("one.xml"), id="in a circle"),
    ],
)
def test_a_file_included_twice_is_refused(one: str, two: str) -> None:
    body = zipped(
        {
            "a.doc.xml": sheet(ANNEX_1),
            "act.xml": act(),
            "one.xml": annex("0001.0001", one),
            "two.xml": annex("0001.0001.0001", two),
        }
    )
    with pytest.raises(ParseError, match=r"(one|two)\.xml more than once"):
        read_formex(body)


def test_files_include_each_other_to_a_bounded_depth(monkeypatch: pytest.MonkeyPatch) -> None:
    files = {"a.doc.xml": sheet(ANNEX_1), "act.xml": act(), "one.xml": annex("0001.0001", "")}
    names = ["one.xml", *(f"{n}.xml" for n in range(5))]
    for name, inside in zip(names, [*names[1:], None], strict=True):
        files[name] = annex("0001.0001", include(inside) if inside else "Deep.", title="")
    assert texts(zipped(files))["anx_1"] == "Deep."
    monkeypatch.setattr(formex, "MAX_INCLUDE_DEPTH", 4)
    with pytest.raises(ParseError, match="more than 4 deep"):
        read_formex(zipped(files))


def test_a_file_that_is_not_in_the_zip_is_named_and_the_rest_is_read(
    caplog: pytest.LogCaptureFixture,
) -> None:
    body = zipped(
        {
            "a.doc.xml": sheet(ANNEX_1, listed("DOC.SUB.PUB", "0001.0002", "gone.xml")),
            "act.xml": act(),
            "one.xml": annex("0001.0001", f"First. {include('lost.xml')}", "lost.xml"),
        }
    )
    assert list(texts(body).values()) == ["In force.", "First."]
    [record] = caplog.records
    assert record.levelno == logging.WARNING
    assert record.getMessage().endswith(
        "act.xml does not hold 2 files it names: gone.xml, lost.xml"
    )
    caplog.clear()
    assert read_formex(INCLUDED)
    assert caplog.records == []


def test_a_file_found_by_its_contents_is_not_named_as_missing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The sheet calls the annex `act.xml`, and the act by a name the ZIP does not have.
    body = zipped(
        {
            "a.doc.xml": sheet(ANNEX_1),
            "act.xml": annex("0001.0001", "First."),
            "other.xml": act(),
        }
    )
    assert texts(body) == {"art_1": "In force.", "anx_1": "First."}
    assert caplog.records == []


def test_an_include_under_wrong_names_is_refused() -> None:
    # The names say nothing here, so neither does the name an include gives.
    body = zipped(
        {
            "act.xml": sheet(ANNEX_1),
            "a.doc.xml": act(),
            "one.xml": annex("0001.0001", include("act.xml")),
        }
    )
    with pytest.raises(ParseError, match="names are on the wrong files"):
        read_formex(body)


def test_included_files_count_towards_the_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    body = zipped(
        {
            "a.doc.xml": sheet(ANNEX_1),
            "act.xml": act(),
            "one.xml": annex("0001.0001", include("two.xml"), "two.xml"),
            "two.xml": annex("0001.0001.0001", "<P>x</P>" * 200),
        }
    )
    assert read_formex(body)
    monkeypatch.setattr(_xml, "MAX_ELEMENTS", 150)
    with pytest.raises(ParseError, match="elements"):
        read_formex(body)


# --- nothing is dropped without a trace ------------------------------------------------- #


def test_a_text_that_nothing_lists_or_includes_is_refused() -> None:
    body = zipped(
        {
            "a.doc.xml": sheet(ANNEX_1),
            "act.xml": act(),
            "one.xml": annex("0001.0001", "First."),
            "two.xml": annex("0001.0002", "Second."),
        }
    )
    with pytest.raises(
        ParseError, match=r"1 text file that nothing lists or includes \(two\.xml\)"
    ):
        read_formex(body)


def test_the_packing_list_of_an_old_consolidation_is_no_text() -> None:
    # As in the ZIPs of 02012R0433-20150701: it names the ZIP's files, and nothing lists it.
    packing = (
        '<!DOCTYPE REQUEST PUBLIC "-//X//EN" "x.dtd">\n<REQUEST><FILE FILE="act.xml"/></REQUEST>'
    )
    files = {"a.doc.xml": sheet(), "act.xml": act(), "x.request.xml": packing}
    assert texts(zipped(files)) == {"art_1": "In force."}


def test_the_texts_of_another_act_in_the_zip_are_left_out(caplog: pytest.LogCaptureFixture) -> None:
    # A ZIP can hold several acts of an OJ issue, each with a sheet of its own.
    files = {
        "a.doc.xml": sheet(ANNEX_1),
        "act.xml": act(),
        "one.xml": annex("0001.0001", "First."),
        "b.doc.xml": sheet().replace("act.xml", "other.xml").replace("0001", "0002"),
        "other.xml": act("Another act.", number="0002"),
        "other-annex.xml": annex("0002.0001", "Of another act."),
    }
    with caplog.at_level(logging.INFO, logger="lawc.collectors.eu_cellar"):
        assert texts(zipped(files)) == {"art_1": "In force.", "anx_1": "First."}
    assert [r.getMessage() for r in caplog.records] == [
        "the Formex ZIP of act.xml also holds 2 files of other acts"
    ]
    # The same act's file is still missed.
    with pytest.raises(ParseError, match=r"nothing lists or includes \(two\.xml\)"):
        read_formex(zipped({**files, "two.xml": annex("0001.0002", "Second.")}))
    # And with one sheet, no file is another act's.
    del files["b.doc.xml"]
    with pytest.raises(ParseError, match="2 text files that nothing lists or includes"):
        read_formex(zipped(files))


def test_a_zip_without_a_sheet_reads_every_text_once() -> None:
    body = zipped(
        {
            "1.xml": act(),
            "2.xml": annex("0001.0001", include("3.xml"), "3.xml"),
            "3.xml": annex("0001.0001.0001", "Third.", title=""),
        }
    )
    assert texts(body) == {"art_1": "In force.", "anx_1": "Third."}


QUOTE, UNQUOTE = '<QUOT.START CODE="2018"/>', '<QUOT.END CODE="2019"/>'


def notice(contents: str, title: str = "") -> str:
    heading = f"<TITLE><TI><P>{title}</P></TI></TITLE>" if title else ""
    return f"<GENERAL {SCHEMA}>{head('0001')}{heading}<CONTENTS>{contents}</CONTENTS></GENERAL>"


@pytest.mark.parametrize(
    ("contents", "expected"),
    [
        pytest.param(
            f"<P>The annex <HT>of 2019</HT> is replaced by: {include('two.xml')} From 1 May.</P>",
            "The annex of 2019 is replaced by:\nANNEX III\nBody.\nFrom 1 May.",
            id="in a sentence",
        ),
        pytest.param(
            f"<P>Replaced by: {include('two.xml')}</P>",
            "Replaced by:\nANNEX III\nBody.",
            id="after text",
        ),
        pytest.param(
            f"<P>{include('two.xml')} From 1 May.</P>",
            "ANNEX III\nBody.\nFrom 1 May.",
            id="before text",
        ),
        pytest.param(
            f"<P><QUOT.START CODE='2018'/>{include('two.xml')}<QUOT.END CODE='2019'/></P>",
            "\u2018\nANNEX III\nBody.\n\u2019",
            id="between quotation marks",
        ),
        pytest.param(
            f"<P>It reads: <LIST><ITEM>{include('two.xml')}</ITEM></LIST> From 1 May.</P>",
            "It reads:\nANNEX III\nBody.\nFrom 1 May.",
            id="deeper in a sentence",
        ),
        pytest.param(
            _point("3.", f"<TXT>It reads:</TXT>{include('two.xml')}"),
            "3. It reads:\nANNEX III\nBody.",
            id="in a point",
        ),
        pytest.param(
            f"<P><QUOT.START CODE='2018'/>{include('two.xml')}</P>",
            "\u2018\nANNEX III\nBody.",
            id="after a quotation mark",
        ),
        pytest.param(
            f"<P>{include('two.xml')}<QUOT.END CODE='2019'/></P>",
            "ANNEX III\nBody.\n\u2019",
            id="before a quotation mark",
        ),
        pytest.param(
            _point("3.", include("two.xml")), "3. ANNEX III\nBody.", id="after a point's number"
        ),
        pytest.param(
            _parag("3.", include("two.xml")),
            "3. ANNEX III\nBody.",
            id="after a paragraph's number",
        ),
        pytest.param(
            _dashes(include("two.xml"), "<P>End.</P>"),
            "\u2014 ANNEX III\nBody.\n\u2014 End.",
            id="after a dash",
        ),
        pytest.param(
            f"<P><HT TYPE='BOLD'>Annex III is replaced by:</HT>{include('two.xml')}</P>",
            "Annex III is replaced by:\nANNEX III\nBody.",
            id="after words in bold",
        ),
    ],
)
def test_a_file_included_in_a_text_is_part_of_that_text(contents: str, expected: str) -> None:
    # Its annex starts no provision of its own, and the words around it are kept.
    files = {
        "a.doc.xml": sheet(),
        "act.xml": notice(contents),
        "two.xml": annex("0001.0001", "Body.", title="ANNEX III"),
    }
    assert texts(zipped(files)) == {"txt": expected}


def test_an_annex_included_between_the_blocks_is_an_annex() -> None:
    # As in an exchange of letters whose annexes are files of their own.
    letter = f"<P>Dear Sir,</P><SIGNATORY><P>Name</P></SIGNATORY>{include('two.xml')}"
    files = {
        "a.doc.xml": sheet(),
        "act.xml": notice(f"{letter}<P>{include('three.xml')}</P><P>End.</P>"),
        "two.xml": annex("0001.0001", "Second.", title="ANNEX I"),
        "three.xml": annex("0001.0002", "Third.", title="ANNEX II"),
    }
    assert texts(zipped(files)) == {
        "txt": "Dear Sir,\nName\nEnd.",
        "anx_I": "Second.",
        "anx_II": "Third.",
    }


def _article(number: str, text: str) -> str:
    return f'<ARTICLE IDENTIFIER="{number}"><ALINEA>{text}</ALINEA></ARTICLE>'


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        (QUOTE, UNQUOTE, "\u2018\nANNEX III\nBody.\n\u2019"),
        ("It reads: ", " From 1 May.", "It reads:\nANNEX III\nBody.\nFrom 1 May."),
        ("<HT>It reads:</HT>", "", "It reads:\nANNEX III\nBody."),
    ],
)
def test_an_include_with_text_beside_it_is_text_also_beside_an_article(
    before: str, after: str, expected: str
) -> None:
    # The block holds an article of the act itself, so it is read piece by piece (W60).
    contents = f"<P>{before}{include('two.xml')}{after}{_article('001', 'In force.')}</P>"
    files = {
        "a.doc.xml": sheet(),
        "act.xml": notice(contents),
        "two.xml": annex("0001.0001", "Body.", title="ANNEX III"),
    }
    assert texts(zipped(files)) == {"txt": expected, "art_1": "In force."}


def test_an_include_is_text_when_the_text_stands_further_out() -> None:
    # The quotation mark stands beside the element that holds the include and an article.
    inside = f"<GR.SEQ>{include('two.xml')}{_article('001', 'In force.')}</GR.SEQ>"
    files = {
        "a.doc.xml": sheet(),
        "act.xml": notice(f"<P>{QUOTE}{inside}</P>"),
        "two.xml": annex("0001.0001", "Body.", title="ANNEX III"),
    }
    assert texts(zipped(files)) == {
        "txt": "\u2018\nANNEX III\nBody.",
        "art_1": "In force.",
    }


def test_a_table_of_includes_with_text_further_out_is_read_as_a_table() -> None:
    row = f"<ROW><CELL>{include('two.xml')}</CELL><CELL>{include('three.xml')}</CELL></ROW>"
    table = f"<TBL><CORPUS>{row}</CORPUS></TBL>"
    files = {
        "a.doc.xml": sheet(),
        "act.xml": notice(f"<P>It reads: {table}{_article('001', 'In force.')}</P>"),
        "two.xml": annex("0001.0001", "One.", title=""),
        "three.xml": annex("0001.0002", "Two.", title=""),
    }
    assert texts(zipped(files)) == {"txt": "It reads:\nOne. | Two.", "art_1": "In force."}


def test_the_text_between_two_articles_is_one_line() -> None:
    between = "Text <HT>in bold</HT>, <DATE>1 May</DATE> and <FORMULA>a = b</FORMULA>."
    contents = f"{_article('001', 'One.')}{between}{_article('002', 'Two.')}"
    files = {"a.doc.xml": sheet(), "act.xml": notice(contents)}
    assert texts(zipped(files))["txt"] == "Text in bold, 1 May and a = b."


def test_the_text_behind_a_block_between_two_articles_is_kept() -> None:
    between = "In front <P>a block</P> behind <HT>it</HT>."
    contents = f"{_article('001', 'One.')}{between}{_article('002', 'Two.')}"
    files = {"a.doc.xml": sheet(), "act.xml": notice(contents)}
    assert texts(zipped(files))["txt"] == "In front\na block\nbehind it."


def _calls(contents: str) -> int:
    """How many function calls it takes to read an act with these contents."""
    body = zipped({"a.doc.xml": sheet(), "act.xml": notice(contents)})
    calls = 0

    def count(_frame: object, event: str, _argument: object) -> None:
        nonlocal calls
        calls += event in ("call", "c_call")

    sys.setprofile(count)
    try:
        read_formex(body)
    finally:
        sys.setprofile(None)
    return calls


# What stands beside an element at every level: in front of what is inside it, and behind.
_BESIDE = (
    ("", ""),
    ("w ", " w"),
    ("<HT>w</HT>", "<HT/>"),
    ("", "<OVER/>b"),
    ("b<OVER/>", ""),
    ("<ROOT/>", ""),
    ("<NO.P>1.</NO.P>", ""),
    ("", "<FORMULA>a</FORMULA>"),
    ("", '<ARTICLE IDENTIFIER="002"><ALINEA>y</ALINEA></ARTICLE>'),
)


@pytest.mark.parametrize(
    "nested",
    [
        # Elements that hold themselves in the stored files, or that the reader treats apart.
        *("P", "HT", "FT", "TXT", "EXPR", "IND", "EXPONENT", "ROOT", "OVERLINE", "SUM"),
        *("FORMULA", "FUNCTION", "NOTE", "QUOT.S", "GR.SEQ", "BLK", "NP", "DIVISION"),
        *("CONTENTS", "ALINEA", "PARAG", "CONSID", "ARTICLE", "TITLE", "OTHER"),
        "FRACTION DIVIDEND/<DIVISOR>2</DIVISOR>",
        "LIST ITEM",
        "DLIST DLIST.ITEM DEFINITION",
        "TBL CORPUS ROW CELL",
    ],
)
def test_the_work_follows_the_size_however_deep_an_element_holds_itself(nested: str) -> None:
    # Three times a level read all that was inside it again: seconds for a small made-up file.
    names, _, last = nested.partition("/")
    opening = "".join(f"<{name}>" for name in names.split())
    closings = [f"</{name}>" for name in reversed(names.split())]
    closing = "".join([closings[0], last, *closings[1:]])
    article = '<ARTICLE IDENTIFIER="001"><ALINEA>x</ALINEA></ARTICLE>'
    for (front, behind), item in product(_BESIDE, ("<HT/>", "<HT>w</HT> ")):
        level = (opening + front, item, behind + closing)
        for around in "{}", "<P><FORMULA>{}</FORMULA></P>":
            both, wide, deep = (
                _calls(around.format(level[0] * d + level[1] * w + level[2] * d) + article)
                for d, w in ((30, 200), (1, 200), (30, 1))
            )
            assert both < 1.7 * (wide + deep), level


@pytest.mark.parametrize("tag", ["P", "HT"])
def test_every_element_is_looked_at_once_however_deep_it_stands(
    tag: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Whether an article stands further in was asked again at every level (W60).
    looked: Counter[int] = Counter()

    def counted(element: ET.Element) -> bool:
        looked[id(element)] += 1
        return has_loose_text(element)

    monkeypatch.setattr("lawc.collectors.eu_cellar.formex.has_loose_text", counted)
    deep = f"<{tag}><HT><HT/></HT>" * 100 + _article("001", "One.") + f"</{tag}>" * 100
    files = {"a.doc.xml": sheet(), "act.xml": notice(deep)}
    assert texts(zipped(files)) == {"art_1": "One."}
    assert max(looked.values()) <= 2


def test_an_included_annex_does_not_count_for_the_acts_own() -> None:
    own = f"<ANNEX>{'<TITLE><TI><P>Annex</P></TI></TITLE>'}<CONTENTS><P>Own.</P></CONTENTS></ANNEX>"
    files = {
        "a.doc.xml": sheet(),
        "act.xml": notice(f"<P>{include('two.xml')}</P>{own}"),
        "two.xml": annex("0001.0001", "Body.", title="Appendix"),
    }
    found = {p.path: (p.number, p.text) for p in provisions(zipped(files))}
    assert found == {"anx_1@2": ("1", "Body."), "anx_1": ("1", "Own.")}


def test_an_included_text_takes_no_path_of_the_acts_own() -> None:
    # As in 42026X1130: its text includes appendices 1 to 6, and its own annexes follow.
    files = {
        "a.doc.xml": sheet(ANNEX_1),
        "act.xml": notice(f"<P>{include('two.xml')}</P><P>{include('three.xml')}</P>"),
        "two.xml": annex("0001.0003", "Appendix 1.", title="Appendix 1"),
        "three.xml": annex("0001.0004", "Appendix 2.", title="Appendix 2"),
        "one.xml": annex("0001.0001", "Part A.", title="Annexes part A"),
    }
    assert [(p.path, p.text) for p in provisions(zipped(files))] == [
        ("anx_1@2", "Appendix 1."),
        ("anx_2", "Appendix 2."),
        ("anx_1", "Part A."),
    ]


def test_an_included_recital_takes_no_path_of_the_acts_own() -> None:
    recital = "<CONSID><NP><NO.P>(1)</NO.P><TXT>{}</TXT></NP></CONSID>"
    files = {
        "a.doc.xml": sheet(),
        "act.xml": notice(include("two.xml") + recital.format("Own.")),
        "two.xml": notice(recital.format("Included.")),
    }
    assert [(p.path, p.text) for p in provisions(zipped(files))] == [
        ("rct_1@2", "(1) Included."),
        ("rct_1", "(1) Own."),
    ]


def test_every_path_is_the_only_one_with_included_files_in_included_files() -> None:
    # The agreement and the text it includes stand before the act's articles, of which two
    # have one number.
    agreement = f"<AGR {SCHEMA}>{head('0001.0001')}{{}}</AGR>"
    files = {
        "a.doc.xml": sheet(),
        "act.xml": notice(
            include("two.xml") + _article("001", "Own.") + _article("001", "Own, again.")
        ),
        "two.xml": agreement.format(_article("001", "Agreed.") + include("three.xml")),
        "three.xml": agreement.format(_article("001", "Deeper.") + _article("002", "Two.")),
    }
    assert [(p.path, p.text) for p in provisions(zipped(files))] == [
        ("art_1@3", "Agreed."),
        ("art_1@4", "Deeper."),
        ("art_2", "Two."),
        ("art_1", "Own."),
        ("art_1@2", "Own, again."),
    ]


def test_text_between_the_units_is_kept() -> None:
    article = '<ARTICLE IDENTIFIER="001"><ALINEA>One.</ALINEA></ARTICLE>'
    body = f"<P>a <HT>b</HT> c {article} d</P>"
    assert texts(zipped({"a.doc.xml": sheet(), "act.xml": notice(body)})) == {
        "txt": "a b c\nd",
        "art_1": "One.",
    }


def test_the_title_of_an_included_file_is_not_the_acts() -> None:
    files = {
        "a.doc.xml": sheet(),
        "act.xml": notice(include("two.xml")),
        "two.xml": annex("0001.0001", "Body.", title="ANNEX III"),
    }
    assert read_formex(zipped(files)).title is None


def test_an_include_and_its_file_may_have_an_upper_case_suffix() -> None:
    files = {
        "a.doc.xml": sheet(),
        "act.xml": act(include("TWO.XML")),
        "TWO.XML": annex("0001.0001", "Body.", title=""),
    }
    assert texts(zipped(files)) == {"art_1": "Body."}


def test_a_file_included_in_an_articles_label_is_refused() -> None:
    # The label becomes the number, so its text would be lost. A picture there is no text.
    article = (
        f"<ACT {SCHEMA}>{head('0001')}<ARTICLE><TI.ART>Article 1{{}}</TI.ART>"
        "<ALINEA>In force.</ALINEA></ARTICLE></ACT>"
    )
    files = {
        "a.doc.xml": sheet(),
        "act.xml": article.format(include("two.xml")),
        "two.xml": annex("0001.0001", "Body."),
    }
    with pytest.raises(ParseError, match="the label of an article includes a file"):
        read_formex(zipped(files))
    picture = {"a.doc.xml": sheet(), "act.xml": article.format(PICTURE)}
    assert texts(zipped(picture)) == {"art_1": "In force."}


def test_a_file_included_in_a_table_row_is_a_cell() -> None:
    row = f"<TBL><CORPUS><ROW><CELL>a</CELL>{include('two.xml')}</ROW></CORPUS></TBL>"
    files = {
        "a.doc.xml": sheet(),
        "act.xml": act(row),
        "two.xml": annex("0001.0001", "Body.", title=""),
    }
    assert texts(zipped(files)) == {"art_1": "a | Body."}


# --- the act is not there --------------------------------------------------------------- #


@pytest.mark.parametrize("folder", ["", "DOC_2/"])
def test_an_annex_is_never_read_as_the_act(folder: str) -> None:
    # The sheet's act is not in the ZIP, and its annex is an agreement, not an ANNEX file.
    agreement = act("Agreed.", number="0001.0001").replace("ACT", "AGR")
    files = {"a.doc.xml": sheet(ANNEX_1), f"{folder}one.xml": agreement}
    with pytest.raises(ParseError, match=r"act\.xml, listed as the act, is not in the ZIP"):
        read_formex(zipped(files))


def test_an_act_under_another_name_is_found_by_its_number() -> None:
    files = {
        "a.doc.xml": sheet(ANNEX_1),
        "0.xml": annex("0001.0001", "First."),
        "1.xml": act(),
    }
    assert texts(zipped(files)) == {"art_1": "In force.", "anx_1": "First."}


def test_a_name_is_found_in_the_folder_of_another_file() -> None:
    # As in 32010D0646 and three more acts: every file has a folder of its own.
    files = {
        "x/DOC_1/a.doc.xml": sheet(ANNEX_1),
        "x/DOC_2/one.xml": annex("0001.0001", include("two.xml"), title=""),
        "x/DOC_3/act.xml": act(),
        "x/DOC_4/two.xml": annex("0001.0001.0001", "Included.", title=""),
    }
    assert texts(zipped(files)) == {"art_1": "In force.", "anx_1": "Included."}


def test_a_name_in_two_folders_is_the_one_beside_the_file_that_gives_it() -> None:
    files = {
        "x/a.doc.xml": sheet(ANNEX_1),
        "x/act.xml": act(include("two.xml")),
        "x/two.xml": annex("0001.0002", "Of the act.", title=""),
        "y/one.xml": annex("0001.0001", include("two.xml"), title=""),
        "y/two.xml": annex("0001.0001.0001", "Of the annex.", title=""),
    }
    assert texts(zipped(files)) == {"art_1": "Of the act.", "anx_1": "Of the annex."}


def test_a_name_in_two_other_folders_is_not_guessed() -> None:
    files = {
        "a.doc.xml": sheet(),
        "act.xml": act(include("two.xml")),
        "x/two.xml": annex("0001.0001", "One."),
        "y/two.xml": annex("0001.0001", "Other."),
    }
    with pytest.raises(ParseError, match="2 text files that nothing lists or includes"):
        read_formex(zipped(files))


def test_a_name_in_another_folder_is_not_used_in_a_zip_with_two_sheets() -> None:
    # It can be a file of the other act. The include is named as missing, and as nothing
    # else includes the file, the ZIP is refused.
    files = {
        "a.doc.xml": sheet(),
        "act.xml": act(include("two.xml")),
        "x/b.doc.xml": sheet(),
        "x/two.xml": annex("0001.0001", "Of the other act."),
    }
    with pytest.raises(ParseError, match="nothing lists or includes"):
        read_formex(zipped(files))


def test_names_that_are_nowhere_do_not_go_through_the_whole_zip_each(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The members' file names are read once, not once more for every include not found.
    files = {"a.doc.xml": sheet(), "act.xml": act("".join(include(f"{n}.xml") for n in range(50)))}
    files |= {f"x/{n}.toc.xml": "<PUBLICATION/>" for n in range(50)}
    calls = Counter[str]()
    basename = posixpath.basename

    def counted(name: str) -> str:
        calls[name] += 1
        return basename(name)

    monkeypatch.setattr(posixpath, "basename", counted)
    archive = FormexZip(zipped(files))
    archive.text("act.xml")
    assert len(archive.missing) == 50
    assert max(calls.values()) == 1


def test_two_texts_of_one_name_are_refused() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("a.doc.xml", sheet(ANNEX_1))
        archive.writestr("act.xml", act())
        archive.writestr("one.xml", annex("0001.0001", "First."))
        with pytest.warns(UserWarning, match="Duplicate name"):
            archive.writestr("one.xml", annex("0001.0001", "Second."))
    with pytest.raises(ParseError, match=r"two files named one\.xml"):
        read_formex(buffer.getvalue())


def test_a_text_of_another_act_without_a_sheet_is_left_out() -> None:
    # As in 32012D0826, whose ZIP holds annexes of the act before it but not that act.
    files = {
        "a.doc.xml": sheet(),
        "act.xml": act(),
        "b.doc.xml": sheet().replace("act.xml", "other.xml").replace("0001", "0002"),
        "other.xml": act("Another act.", number="0002"),
        "third.xml": annex("0003.0001", "Of a third act."),
    }
    assert texts(zipped(files)) == {"art_1": "In force."}


def test_the_schema_is_told_without_reading_the_included_files() -> None:
    assert declared_family(INCLUDED) == "formex-05"


# --- notes ------------------------------------------------------------------------------ #


def test_a_note_in_a_table_cell_follows_the_text() -> None:
    table = (
        "<TBL><CORPUS><ROW><CELL>Species<NOTE><P>In the wild.</P></NOTE></CELL><CELL>Cod</CELL>"
        "</ROW></CORPUS></TBL>"
    )
    body = zipped({"a.doc.xml": sheet(), "act.xml": act(f"See:<NOTE>Above.</NOTE> {table}")})
    assert texts(body)["art_1"] == ("See:\nSpecies | Cod\nnote 1: Above.\nnote 2: In the wild.")


def test_a_note_in_a_note_follows_it() -> None:
    note = "<NOTE><P>Outer.<NOTE><P>Inner.</P></NOTE></P></NOTE>"
    body = zipped({"a.doc.xml": sheet(), "act.xml": act(f"Text.{note} More.<NOTE>Last.</NOTE>")})
    assert texts(body)["art_1"] == ("Text. More.\nnote 1: Outer.\nnote 2: Inner.\nnote 3: Last.")


def test_a_note_in_a_heading_is_the_first_note() -> None:
    articles = (
        '<ARTICLE IDENTIFIER="001"><TI.ART>Article 1<NOTE><P>On the number.</P></NOTE></TI.ART>'
        "<STI.ART><P>Scope<NOTE><P>On the heading.</P></NOTE></P></STI.ART>"
        "<ALINEA>Text.<NOTE><P>On the text.</P></NOTE></ALINEA></ARTICLE>"
    )
    text = act().replace('<ARTICLE IDENTIFIER="001"><ALINEA>In force.</ALINEA></ARTICLE>', articles)
    title = "ANNEX I</P></TI><STI><P>List<NOTE><P>As amended.</P></NOTE></P></STI><TI><P>"
    files = {"a.doc.xml": sheet(ANNEX_1), "act.xml": text}
    files["one.xml"] = annex("0001.0001", "Cod.<NOTE><P>Fresh.</P></NOTE>", title=title)
    [article, added] = provisions(zipped(files))
    assert (article.path, article.heading) == ("art_1", "Scope")
    assert (
        article.text
        == "Text.\nnote 1: On the number.\nnote 2: On the heading.\nnote 3: On the text."
    )
    assert (added.path, added.heading) == ("anx_I", "ANNEX I List")
    assert added.text == "Cod.\nnote 1: As amended.\nnote 2: Fresh."


def test_a_note_in_a_title_that_is_also_text_comes_once() -> None:
    # A title deeper in the annex is its heading and stays in its text.
    inside = "<GR.SEQ><TITLE><TI><P>List<NOTE><P>As amended.</P></NOTE></P></TI></TITLE></GR.SEQ>"
    files = {"a.doc.xml": sheet(ANNEX_1), "act.xml": act()}
    files["one.xml"] = annex("0001.0001", "Cod.", title="").replace(
        "<CONTENTS>", "<CONTENTS>" + inside
    )
    [_, added] = provisions(zipped(files))
    assert (added.heading, added.text) == ("List", "List\nCod.\nnote 1: As amended.")


def test_an_annex_of_notes_alone_keeps_its_heading_as_its_text() -> None:
    title = "ANNEX I<NOTE><P>Repealed.</P></NOTE>"
    files = {"a.doc.xml": sheet(ANNEX_1), "act.xml": act()}
    files["one.xml"] = annex("0001.0001", "", title=title)
    assert texts(zipped(files))["anx_I"] == "ANNEX I\nnote 1: Repealed."


# --- numbers ---------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("inside", "expected"),
    [
        pytest.param(
            _point(
                "2.",
                f"<P><LIST><ITEM>{_point('(a)', '<TXT>One.</TXT>')}</ITEM>"
                f"<ITEM>{_point('(b)', '<TXT>Two.</TXT>')}</ITEM></LIST></P>",
            ),
            "2. (a) One.\n(b) Two.",
            id="another number",
        ),
        pytest.param(
            _point("1.", f"<P>{_point('A.', _point('(i)', '<TXT>One.</TXT>'))}</P>"),
            "1. A. (i) One.",
            id="two more numbers",
        ),
        pytest.param(
            _point(
                "(a)",
                '<P><LIST TYPE="DASH"><ITEM><P>One.</P></ITEM><ITEM><P>Two.</P></ITEM></LIST></P>',
            ),
            "(a) — One.\n— Two.",
            id="a list with dashes",
        ),
        pytest.param(
            _point(
                "(b)",
                "<TBL><CORPUS><ROW><CELL>Cod</CELL><CELL>5</CELL></ROW></CORPUS></TBL><P>Text.</P>",
            ),
            "(b)\nCod | 5\nText.",
            id="a table",
        ),
        pytest.param(
            _point(
                "(a)",
                '<P><LIST TYPE="DASH"><ITEM><P/></ITEM><ITEM><P>Two.</P></ITEM></LIST></P>',
            ),
            "(a) — Two.",
            id="an empty dash",
        ),
        pytest.param(
            _point("1.", "") + '<LIST TYPE="DASH"><ITEM><P/></ITEM></LIST><P>Text.</P>',
            "1.\nText.",
            id="an empty dash after the point",
        ),
        pytest.param(_point("1.", "") + "<P>Text.</P>", "1. Text.", id="text after the point"),
        pytest.param(_point("1.", _point("(a)", "")) + "<P>Text.</P>", "1. (a) Text.", id="nested"),
        pytest.param(
            _point("1.", "") + "<P>Text <NO.P>(a)</NO.P> more.</P>",
            "1. Text (a) more.",
            id="a number inside a line",
        ),
        pytest.param(
            _point("(c)", "") + _point("(d)", "<TXT>Text.</TXT>"), "(c)\n(d) Text.", id="no text"
        ),
        pytest.param(
            _quoted(_parag("2.", PICTURE) + _parag("3.", "Text.")),
            "2.\n3. Text.",
            id="a quoted paragraph that is a picture",
        ),
        pytest.param(
            _quoted(_parag("2.") + _parag("3.") + _parag("4.", "Text.")),
            "2.\n3.\n4. Text.",
            id="quoted paragraphs without text",
        ),
        pytest.param(
            _quoted(_parag("2.", _point("(a)", "")) + _parag("3.", "Text.")),
            "2. (a)\n3. Text.",
            id="a point without text in a quoted paragraph",
        ),
        pytest.param(
            "<P><NO.P>1.</NO.P></P><P><NO.P>2.</NO.P>Text.</P>", "1.\n2. Text.", id="in a P"
        ),
        pytest.param(
            "<LIST><ITEM><NO.P>1.</NO.P></ITEM><ITEM><NO.P>2.</NO.P><P>Text.</P></ITEM></LIST>",
            "1.\n2. Text.",
            id="in an ITEM",
        ),
        pytest.param(
            _point("2.", f"<P>{_point('', '')}</P><P>{_point('(a)', '<TXT>Text.</TXT>')}</P>"),
            "2. (a) Text.",
            id="an empty number is none",
        ),
        pytest.param(
            _point("1.", _dashes(f"<P>One.</P>{_quoted(_parag('2.', PICTURE))}", "<P>Two.</P>")),
            "1. — One.\n2.\n— Two.",
            id="a dash that quotes a paragraph without text",
        ),
        pytest.param(
            _point("1.", _dashes(f"<P>One.</P>{_quoted(_parag('2.', PICTURE))}")),
            "1. — One.\n2.",
            id="a last dash that quotes a paragraph without text",
        ),
        pytest.param(
            _dashes(f"<P>One.</P>{_quoted(_parag('2.', PICTURE))}", "<P>Two.</P>"),
            "— One.\n2.\n— Two.",
            id="such a dash outside a point",
        ),
        pytest.param(
            _point("1.", _dashes(_quoted(_parag("2.", PICTURE)), "<P>Two.</P>")),
            "1. 2.\n— Two.",
            id="a dash that is only a paragraph without text",
        ),
        pytest.param(
            _point("1.", _dashes(_dashes("<P/>", "<P>One.</P>"), "<P>Two.</P>")),
            "1. — — One.\n— Two.",
            id="dashes in a dash",
        ),
    ],
)
def test_a_number_that_no_text_follows_directly_is_kept(inside: str, expected: str) -> None:
    body = zipped({"a.doc.xml": sheet(), "act.xml": act(inside)})
    assert texts(body)["art_1"] == expected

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
import re
import zipfile
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from lawc.collectors.base import NormalizedProvision, ParseError
from lawc.collectors.eu_cellar import _xml, formex
from lawc.collectors.eu_cellar.formex import declared_family, read_formex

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


def _runs(element: ET.Element) -> list[str]:
    """Every run of text outside the metadata, in document order."""
    if element.tag in formex._METADATA:
        return []
    runs = [element.text or ""]
    for child in element:
        runs += _runs(child)
        runs.append(child.tail or "")
    return runs


def _letters(text: str) -> str:
    return re.sub(r"\W+", "", text)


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
            source.update(_letters("".join(_runs(ET.fromstring(data)))))  # noqa: S314 - our fixtures
    output: Counter[str] = Counter()
    for provision in provisions(body):
        # The reader's own words: `note 1:` before a note.
        text = re.sub(r"(?m)^note \d+: ", "", provision.text)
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


def _point(number: str, inside: str) -> str:
    return f"<NP><NO.P>{number}</NO.P>{inside}</NP>"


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
    ],
)
def test_a_number_that_no_text_follows_directly_is_kept(inside: str, expected: str) -> None:
    body = zipped({"a.doc.xml": sheet(), "act.xml": act(inside)})
    assert texts(body)["art_1"] == expected

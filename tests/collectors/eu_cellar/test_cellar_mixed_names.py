"""A Formex ZIP whose file names are on the wrong files (W56).

In some of CELLAR's ZIPs the description sheet, the act and the pictures carry each other's
names. The sheet was then read as the act (a title and some numbers), or a picture as XML.
Four real ZIPs, the first three byte-identical as CELLAR served them:

- `swapped_names_consolidation_en` (a golden fixture): Regulation (EC) No 403/2009. Sheet
  and act carry each other's names.
- `formex-names-on-pictures-32014L0047-en.zip`: Directive 2014/47/EU. Both XML names are on
  pictures, the sheet and the act have picture names.
- `formex-names-moved-32013D0410-en.zip`: Decision 2013/410/EU, an act and seven annexes.
  Every name has moved one place.
- `names_moved_regulation_en` (a golden fixture, without its pictures): Regulation (EU)
  2015/864, an act and an annex that includes eight files. The names have moved, and the
  sheet lists only the act and the annex.
"""

import io
import re
import zipfile
from collections.abc import Mapping
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest

from lawc.collectors.base import NormalizedProvision, ParseError
from lawc.collectors.eu_cellar import _xml, formex
from lawc.collectors.eu_cellar.formex import declared_family, read_formex

RECORDED = Path(__file__).with_name("recorded")
FIXTURES = Path(formex.__file__).with_name("fixtures")
SWAPPED = (FIXTURES / "swapped_names_consolidation_en.raw.zip").read_bytes()
ON_PICTURES = (RECORDED / "formex-names-on-pictures-32014L0047-en.zip").read_bytes()
MOVED = (RECORDED / "formex-names-moved-32013D0410-en.zip").read_bytes()
INCLUDING = (FIXTURES / "names_moved_regulation_en.raw.zip").read_bytes()
SHEET_WORDS = ("20090514", "20140403", "20130710")  # a date as only the sheets print it

SCHEMA = (
    'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" '
    'xsi:noNamespaceSchemaLocation="http://formex.publications.europa.eu/schema/'
    'formex-05.51-20130501.xd"'
)
PICTURE = b"II*\x00" + bytes(range(256))


def provisions(body: bytes) -> tuple[NormalizedProvision, ...]:
    return tuple(read_formex(body).units.provisions())


def paths(body: bytes) -> list[str]:
    return [p.path for p in provisions(body)]


def zipped(files: Mapping[str, str | bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def members(body: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def sheet(*listed: tuple[str | None, str], language: str = "EN", celex: str | None = None) -> str:
    """A description sheet that lists (number, file name) for the act and its annexes."""
    parts = []
    for place, (number, name) in enumerate(listed):
        tag = "DOC.SUB.PUB" if place else "DOC.MAIN.PUB"
        attribute = f' NO.SEQ="{number}"' if number else ""
        facts = "" if place else f"<LG.DOC>{language}</LG.DOC>"
        if celex and not place:
            facts += f"<NO.CELEX>{celex}</NO.CELEX>"
        parts.append(f'<{tag}{attribute}>{facts}<REF.PHYS FILE="{name}" TYPE="DOC.XML"/></{tag}>')
    return f"<DOC {SCHEMA}><FMX>{''.join(parts)}</FMX></DOC>"


def instance(number: str | None, language: str = "EN") -> str:
    own = f"<NO.SEQ>{number}</NO.SEQ>" if number else ""
    return f"<BIB.INSTANCE><LG.DOC>{language}</LG.DOC>{own}</BIB.INSTANCE>"


def act(number: str | None = "0001", *, language: str = "EN", celex: str = "") -> str:
    family = f"<FAM.COMP><NO.CELEX>{celex}</NO.CELEX></FAM.COMP>" if celex else ""
    return (
        f"<ACT {SCHEMA}>{instance(number, language)}{family}<ENACTING.TERMS>"
        '<ARTICLE IDENTIFIER="001"><ALINEA>In force.</ALINEA></ARTICLE></ENACTING.TERMS></ACT>'
    )


def annex(number: str | None, text: str) -> str:
    return (
        f"<ANNEX {SCHEMA}>{instance(number)}<TITLE><TI><P>ANNEX</P></TI></TITLE>"
        f"<CONTENTS><P>{text}</P></CONTENTS></ANNEX>"
    )


# --- the real ZIPs ---------------------------------------------------------------------- #


def test_a_swapped_sheet_and_act_give_the_act() -> None:
    found = provisions(SWAPPED)
    assert [p.path for p in found if p.path.startswith("art_")] == ["art_1", "art_2"]
    assert "L-valine" in " ".join(p.text for p in found)
    assert not any(word in p.text for p in found for word in SHEET_WORDS)


def test_an_act_and_sheet_under_picture_names_are_found() -> None:
    found = provisions(ON_PICTURES)
    assert len(found) == 35
    assert sum(len(p.text) for p in found) > 100_000
    assert not any(word in p.text for p in found for word in SHEET_WORDS)


def test_an_act_with_seven_annexes_is_put_in_order_by_number() -> None:
    found = provisions(MOVED)
    assert [p.path for p in found if p.path.startswith("art_")]
    annexes = [p for p in found if p.path.startswith("anx_")]
    numerals = ["I", "II", "III", "IV", "V", "VI", "VII"]
    assert [(p.heading or "").split()[:2] for p in annexes] == [["ANNEX", n] for n in numerals]
    assert not any(word in p.text for p in found for word in SHEET_WORDS)


def test_the_files_that_an_annex_includes_are_put_in_order_by_number() -> None:
    found = {p.path: p for p in provisions(INCLUDING)}
    recitals, articles = [f"rct_{n}" for n in range(1, 8)], [f"art_{n}" for n in range(1, 4)]
    assert list(found) == ["txt", *recitals, *articles, "anx_1"]
    titles = re.findall(r"(?m)^.?ANNEX [IVX]+\b", found["anx_1"].text)
    numerals = ["I", "II", "III", "IV", "V", "VI", "VII", "VIII"]
    assert [title.split()[-1] for title in titles] == numerals


@pytest.mark.parametrize("body", [SWAPPED, ON_PICTURES, MOVED, INCLUDING])
def test_the_declared_family_is_that_of_the_text_that_is_read(body: bytes) -> None:
    family = read_formex(body).family
    assert family is not None
    assert declared_family(body) == family


@pytest.mark.parametrize("body", [SWAPPED, ON_PICTURES, MOVED, INCLUDING])
def test_it_reads_as_the_same_files_under_their_right_names(body: bytes) -> None:
    texts: dict[str, bytes] = {}
    sheets: dict[str, bytes] = {}
    pictures: dict[str, bytes] = {}
    for data in members(body).values():
        head = data[:600]
        if not head.lstrip().startswith(b"<"):
            pictures[f"{len(pictures)}.tif"] = data
        elif b"<DOC " in head:
            sheets["X.doc.xml"] = data
        else:
            own = re.search(rb"<NO\.SEQ>([^<]+)</NO\.SEQ>", data.partition(b"</BIB.INSTANCE>")[0])
            texts[own.group(1).decode() if own else "0001"] = data
    listing = re.findall(rb'NO\.SEQ="([^"]+)".*?<REF\.PHYS FILE="([^"]+)"', sheets["X.doc.xml"])
    right = {name.decode(): texts[number.decode()] for number, name in listing}
    for number, data in texts.items():
        text = data.partition(b"</BIB.INSTANCE>")[2]
        for place, name in enumerate(re.findall(rb'FILEREF="([^"]+\.xml)"', text), start=1):
            right[name.decode()] = included = texts[f"{number}.{place:04}"]
            # The name says the page as well: `L_2015139EN.01000802.xml` begins on page 8.
            [page] = re.findall(rb"</NO\.SEQ><PAGE\.FIRST>(\d+)<", included)
            assert int(name.split(b".")[1][2:6]) == int(page)
    assert len(right) == len(texts)
    assert provisions(body) == provisions(zipped({**sheets, **right, **pictures}))


# --- an annex under the act's name -------------------------------------------------------- #


def test_an_annex_under_the_acts_name_is_put_in_order_by_number() -> None:
    files = {
        "X.doc.xml": sheet(("0001", "X.xml"), ("0001.0001", "Y.xml")),
        "X.xml": annex("0001.0001", "Annex text."),
        "Y.xml": act(),
    }
    body = zipped(files)
    assert [(p.path, p.text) for p in provisions(body)] == [
        ("art_1", "In force."),
        ("anx_1", "Annex text."),
    ]
    assert declared_family(body) == "formex-05"


def test_an_appendix_that_the_sheet_nests_in_its_annex_is_one_text() -> None:
    nested = sheet(("0001", "X.xml"), ("0001.0001", "Y.xml")).replace(
        "</DOC.SUB.PUB>",
        '<DOC.SUB.PUB NO.SEQ="0001.0001.0001"><REF.PHYS FILE="Z.xml" TYPE="DOC.XML"/>'
        "</DOC.SUB.PUB></DOC.SUB.PUB>",
    )
    files = {
        "X.doc.xml": nested,
        "X.xml": annex("0001.0001.0001", "Appendix."),
        "Y.xml": act(),
        "Z.xml": annex("0001.0001", "Annex text."),
    }
    texts = [p.text for p in provisions(zipped(files))]
    assert texts == ["In force.", "Annex text.", "Appendix."]


@pytest.mark.parametrize(
    "extra",
    [
        {"Y.xml": act("0002")},  # another act
        {"Y.xml": act(), "Z.xml": annex("0001.0002", "Not in the sheet.")},
        {"Y.xml": annex("0001.0002", "No act at all.")},
    ],
)
def test_an_annex_under_the_acts_name_is_refused_when_the_order_is_in_doubt(
    extra: dict[str, str | bytes],
) -> None:
    body = zipped(
        {
            "X.doc.xml": sheet(("0001", "X.xml"), ("0001.0001", "Y.xml")),
            "X.xml": annex("0001.0001", "Annex text."),
            **extra,
        }
    )
    with pytest.raises(ParseError, match=r"X\.xml, listed as the act, is an ANNEX file"):
        read_formex(body)
    assert declared_family(body) is None


# --- nothing but a ParseError -------------------------------------------------------------- #


@pytest.mark.parametrize("number", ["1" * 5000, "0001." * 3000 + "1", "\u0661", "0001.", ""])
def test_a_number_that_is_none_says_nothing(number: str) -> None:
    right = zipped({"X.doc.xml": sheet((number, "X.xml")), "X.xml": act(number)})
    assert paths(right) == ["art_1"]
    assert declared_family(right) == "formex-05"
    files = {
        "X.xml": sheet((number, "X.xml"), ("0001.0001", "Y.xml")),
        "X.doc.xml": act(number),
        "Y.xml": annex("0001.0001", "a"),
    }
    with pytest.raises(ParseError, match="order of its 2 texts"):
        read_formex(zipped(files))
    assert declared_family(zipped(files)) is None


@pytest.mark.parametrize("name", ["\u00e9.tif", "\u00e9.xml"])
def test_a_local_name_that_is_not_utf_8_is_a_parse_error(name: str) -> None:
    body = bytearray(zipped({"X.xml": sheet(("0001", "X.xml")), name: act()}))
    body[body.index(name.encode())] = 0xFF  # the first is the local header's
    with pytest.raises(ParseError, match="is neither XML nor a TIFF picture"):
        read_formex(bytes(body))
    assert declared_family(bytes(body)) is None


def test_a_local_name_that_is_not_utf_8_is_a_parse_error_when_names_are_right() -> None:
    name = "\u00e9.xml"
    body = bytearray(zipped({"X.doc.xml": sheet(("0001", name)), name: act()}))
    body[body.index(name.encode(), body.index(b"</DOC>") if b"</DOC>" in body else 0)] = 0xFF
    with pytest.raises(ParseError, match="cannot be read"):
        read_formex(bytes(body))
    assert declared_family(bytes(body)) is None


# --- names that are right, or say nothing ------------------------------------------------ #


def test_right_names_need_no_numbers() -> None:
    files = {
        "X.doc.xml": sheet((None, "X.xml"), (None, "Y.xml")),
        "X.xml": act(None),
        "Y.xml": annex(None, "First."),
    }
    assert paths(zipped(files)) == ["art_1", "anx_1"]


@pytest.mark.parametrize(
    ("listed", "own"),
    [
        (("0001.0001", "0001.0002"), ("0001.0001", "0001.0001")),  # double in the files
        (("0001.0001", "0001.0001"), ("0001.0002", "0001.0001")),  # double in the sheet
        (("0001.0001", "0001.0001"), ("0001.0001", "0001.0001")),  # double in both
        (("0001.0001", "0001.0002"), ("0001.0002", None)),  # missing in a file
        ((None, "0001.0002"), ("0001.0002", "0001.0001")),  # missing in the sheet
        (("0001.0001", "0001.0002"), ("0001.0002", "0001.0003")),  # another number
        (("0001.0001", "0001.0002"), ("0001.0002", "0001.0001")),  # the other way round
    ],
)
def test_right_names_decide_whatever_the_numbers_say(
    listed: tuple[str | None, str | None], own: tuple[str | None, str | None]
) -> None:
    files = {
        "X.doc.xml": sheet(("0001", "X.xml"), (listed[0], "Y.xml"), (listed[1], "Z.xml")),
        "X.xml": act(),
        "Y.xml": annex(own[0], "Under Y."),
        "Z.xml": annex(own[1], "Under Z."),
    }
    assert [p.text for p in provisions(zipped(files))] == ["In force.", "Under Y.", "Under Z."]


@pytest.mark.parametrize(
    ("listed", "own", "message"),
    [
        (("001.001", "001.002"), ("0001.0002", "0001.0001"), None),  # of another width
        (("0001.0001", "0001.0001"), ("0001.0001", "0001.0001"), "order of its 3 texts"),
        (("0001.0001", "0001.0001"), ("0001.0001", "0001.0002"), "order of its 3 texts"),
        (("0001.0001", "0001.0002"), ("0001.0001", "0001.0001"), "order of its 3 texts"),
        ((None, "0001.0002"), ("0001.0002", "0001.0001"), "order of its 3 texts"),
    ],
)
def test_wrong_names_need_numbers_that_match_one_for_one(
    listed: tuple[str | None, str], own: tuple[str, str], message: str | None
) -> None:
    body = zipped(
        {
            "X.doc.xml": annex(own[0], f"Annex {own[0]}."),
            "X.xml": sheet(("0001", "X.xml"), (listed[0], "Y.xml"), (listed[1], "Z.xml")),
            "Y.xml": act(),
            "Z.xml": annex(own[1], f"Annex {own[1]}."),
        }
    )
    if message is None:
        texts = [p.text for p in provisions(body)]
        assert texts == ["In force.", "Annex 0001.0001.", "Annex 0001.0002."]
        return
    with pytest.raises(ParseError, match=message):
        read_formex(body)


def including(number: str, *names: str) -> str:
    files = "".join(f'<INCL.ELEMENT FILEREF="{name}"/>' for name in names)
    return annex(number, "Before.").replace("</CONTENTS>", f"{files}</CONTENTS>")


@pytest.mark.parametrize(
    ("annexes", "text"),
    [
        (
            [including("0001.0001", "Y.xml", "Z.xml"), annex("1.1.2", "2."), annex("1.1.1", "1.")],
            "Before. ANNEX 1. ANNEX 2.",
        ),
        (  # one in the other
            [
                including("0001.0001", "Y.xml"),
                including("0001.0001.0001", "Z.xml"),
                annex("0001.0001.0001.0001", "1."),
            ],
            "Before. ANNEX Before. ANNEX 1.",
        ),
        # Every doubt is a refusal: a number that is missing, too many, twice or another's.
        ([including("0001.0001", "Y.xml", "Z.xml"), annex("0001.0001.0001", "1.")], None),
        ([including("0001.0001", "Y.xml"), annex("0001.0001.0002", "2.")], None),
        ([including("0001.0001"), annex("0001.0001.0001", "1.")], None),
        (
            [including("0001.0001", "Y.xml"), *(annex(f"0001.0001.{n:04}", "x") for n in (1, 2))],
            None,
        ),
        ([including("0001.0001", "Y.xml"), *[annex("0001.0001.0001", "x")] * 2], None),
        ([including("0001.0001", "Y.xml"), annex("0001.0002.0001", "1.")], None),
        ([including("0001.0001", "Y.xml"), annex("0002.0001.0001", "1.")], None),
        ([including("0001.0001", "Y.xml"), annex(None, "1.")], None),
        ([including("0001.0001", "X.xml"), annex("0001.0002", "1.")], None),
    ],
)
def test_wrong_names_need_a_number_for_each_included_file(
    annexes: list[str], text: str | None
) -> None:
    others = dict(zip(("Z.xml", "V.xml", "W.xml"), annexes[1:], strict=False))
    body = zipped(
        {
            "X.doc.xml": sheet(("0001", "X.xml"), ("0001.0001", "Y.xml")),
            "X.xml": annexes[0],
            "Y.xml": act(),
            **others,
        }
    )
    if text is None:
        with pytest.raises(ParseError, match=r"names are on the wrong files|nothing lists"):
            read_formex(body)
        return
    assert [(p.path, " ".join(p.text.split())) for p in provisions(body)][1:] == [("anx_1", text)]


def _with_an_appendix(included: str, *more: str) -> bytes:
    """Names on the wrong files. The sheet lists an appendix of the annex, which the annex does
    not include."""
    parts = (("0001", "X.xml"), ("0001.0001", "Y.xml"), ("0001.0001.0001", "Z.xml"))
    files = {
        "X.doc.xml": sheet(*parts),
        "X.xml": included,
        "Y.xml": act(),
        "Z.xml": annex("0001.0001.0001", "Listed appendix."),
    }
    return zipped(files | dict(zip(("P.xml", "V.xml"), more, strict=False)))


def test_wrong_names_and_an_included_file_that_is_not_there() -> None:
    """The listed appendix has the next number, and is not the file that the annex includes."""
    two = including("0001.0001", "P.xml", "Q.xml")
    for body in (
        _with_an_appendix(including("0001.0001", "P.xml")),
        _with_an_appendix(two, annex("0001.0001.0002", "Included.")),
    ):
        with pytest.raises(ParseError, match="names are on the wrong files"):
            read_formex(body)


@pytest.mark.parametrize(("given", "is_there"), [("P.xml", True), ("f/P.xml", True), ("Q.xml", 0)])
def test_the_name_of_an_included_file_has_to_be_on_some_file(given: str, is_there: bool) -> None:
    files = {
        "X.doc.xml": sheet(("0001", "X.xml"), ("0001.0001", "Y.xml")),
        "X.xml": including("0001.0001", given),
        "Y.xml": act(),
        "P.xml": annex("0001.0001.0001", "Included."),
    }
    if is_there:
        assert provisions(zipped(files))[1].text.endswith("Included.")
        return
    with pytest.raises(ParseError, match=f"no file of the name {given}"):
        read_formex(zipped(files))


@pytest.mark.parametrize(
    "others",
    [
        {"P.xml": annex("0001.0001.0001", "Listed appendix.")},
        {"P.xml": PICTURE, "Z.xml": annex("0001.0001.0001", "Listed appendix.")},
    ],
)
def test_a_listed_appendix_never_stands_in_for_an_included_file(
    others: dict[str, str | bytes],
) -> None:
    """The text of `P.xml` is not in the ZIP. Its name is on the appendix, or on a picture."""
    parts = (("0001", "X.xml"), ("0001.0001", "Y.xml"), ("0001.0001.0001", "Z.xml"))
    files = {"X.doc.xml": sheet(*parts), "X.xml": including("0001.0001", "P.xml"), "Y.xml": act()}
    with pytest.raises(ParseError, match="or its sheet lists that one"):
        read_formex(zipped({**files, **others}))


def test_the_name_of_an_included_file_is_on_a_picture() -> None:
    body = zipped(
        {
            "X.doc.xml": sheet(("0001", "X.xml"), ("0001.0001", "Y.xml")),
            "X.xml": including("0001.0001", "P.xml"),
            "Y.xml": act(),
            "P.xml": PICTURE,
            "P.tif": annex("0001.0001.0001", "Included."),
        }
    )
    [_, shown] = provisions(body)
    assert " ".join(shown.text.split()) == "Before. ANNEX Included."


@pytest.mark.parametrize("name", ["Z.xml", "Z.doc.xml", "Z.toc.xml", "Z.tif"])
def test_a_text_that_nothing_names_is_refused_under_any_name(name: str) -> None:
    """The names say nothing here, so none is a reason to leave a text out."""
    body = zipped(
        {
            "X.doc.xml": sheet(("0001", "X.xml"), ("0001.0001", "Y.xml")),
            "X.xml": annex("0001.0001", "Annex text."),
            "Y.xml": act(),
            name: annex("0001.0001.0001", "Dropped."),
        }
    )
    with pytest.raises(ParseError, match="nothing lists or includes"):
        read_formex(body)


# --- the sheet never becomes text -------------------------------------------------------- #


@pytest.mark.parametrize(
    "files",
    [
        {"X.xml": sheet(("0001", "X.xml"))},  # alone, under the act's name
        {"X.doc.xml": sheet(("0001", "X.xml")), "X.xml": sheet(("0001", "X.xml"))},
        {"X.xml": act(), "Y.xml": sheet(("0001", "X.xml"), ("0001.0001", "Y.xml"))},
        {  # as an annex
            "X.doc.xml": sheet(("0001", "X.xml"), ("0001.0001", "Y.xml")),
            "X.xml": act(),
            "Y.xml": sheet(("0001", "X.xml")),
        },
        {  # the sheet's root too far into the file to be seen at its start
            "X.doc.xml": sheet(("0001", "X.xml")),
            "X.xml": f"<!--{'x' * 100_000}-->" + sheet(("0001", "X.xml")),
        },
        {  # the same, as an annex
            "X.doc.xml": sheet((None, "X.xml"), (None, "Y.xml")),
            "X.xml": act(None),
            "Y.xml": f"<!--{'x' * 100_000}-->" + sheet(("0001", "X.xml")),
        },
        {
            "X.doc.xml": sheet(("0001", "X.xml")),
            "X.xml": f"<PUBLICATION {SCHEMA}><P>a</P></PUBLICATION>",
        },
    ],
)
def test_a_sheet_never_becomes_a_document_or_a_provision(files: dict[str, str | bytes]) -> None:
    with pytest.raises(ParseError):
        read_formex(zipped(files))


def test_without_a_descriptor_name_the_act_is_still_found() -> None:
    files: dict[str, str | bytes] = {"A.xml": sheet(("0001", "B.xml")), "B.xml": act()}
    assert paths(zipped(files)) == ["art_1"]


# --- wrong names that leave a doubt are refused ------------------------------------------- #


@pytest.mark.parametrize(
    ("files", "message"),
    [
        (
            {
                "X.xml": sheet(("0001", "X.xml"), ("0001.0001", "Y.xml")),
                "Y.xml": act(),
                "X.doc.xml": annex(None, "a"),
            },
            "order of its 2 texts is not known",
        ),
        (
            {
                "X.xml": sheet(("0001", "X.xml"), ("0001.0001", "Y.xml")),
                "Y.xml": act(),
                "X.doc.xml": annex("0001.0002", "a"),
            },
            "order of its 2 texts is not known",
        ),
        (
            {"X.xml": sheet(("0001", "X.xml"), ("0001.0001", "Y.xml")), "X.doc.xml": act()},
            "lists 2 texts and it holds 1",
        ),
        ({"X.xml": PICTURE, "X.doc.xml": act()}, "0 description sheets"),
        (
            {
                "X.xml": sheet(("0001", "X.xml")),
                "Y.xml": sheet(("0001", "X.xml")),
                "X.doc.xml": act(),
            },
            "2 description sheets",
        ),
        ({"X.xml": PICTURE, "X.doc.xml": sheet(("0001", "X.xml"))}, "lists 1 texts and it holds 0"),
        (
            {"X.xml": sheet(("0001", "X.xml")), "X.doc.xml": act(), "X.bin": b"\x01\x02"},
            r"X\.bin is neither XML nor a TIFF picture",
        ),
        ({"X.xml": sheet(("0001", "X.xml"), language="NL"), "X.doc.xml": act()}, "language"),
        (
            {
                "X.xml": sheet(("0001", "X.xml"), celex="32009R0403"),
                "X.doc.xml": act(celex="32009R0404"),
            },
            "32009R0403.*32009R0404",
        ),
        ({"X.xml": sheet(("0002", "X.xml")), "X.doc.xml": act("0001")}, "number"),
    ],
)
def test_wrong_names_that_leave_a_doubt_are_refused(
    files: dict[str, str | bytes], message: str
) -> None:
    body = zipped(files)
    with pytest.raises(ParseError, match=message):
        read_formex(body)
    assert declared_family(body) is None


def test_the_sheet_and_the_act_are_compared_on_the_whole_act() -> None:
    late = act(celex="32009R0404").replace("<FAM.COMP>", f"<!--{'x' * 100_000}--><FAM.COMP>")
    files = {"X.xml": sheet(("0001", "X.xml"), celex="32009R0403"), "X.doc.xml": late}
    with pytest.raises(ParseError, match="differ in CELEX number"):
        read_formex(zipped(files))


# --- the bounds hold under a picture's name ----------------------------------------------- #


def hidden(text: str) -> bytes:
    """An act under a picture's name, its own name on a picture."""
    return zipped({"X.doc.xml": sheet(("0001", "X.xml")), "X.xml": PICTURE, "X.tif": text})


def test_the_size_and_ratio_bounds_hold_under_a_picture_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert paths(hidden(act())) == ["art_1"]
    padded = act() + " " * (2 * 1024 * 1024)
    with pytest.raises(ParseError, match=r"X\.tif expands"):
        read_formex(hidden(padded))
    monkeypatch.setattr(formex, "MAX_RATIO", 10**6)
    assert paths(hidden(padded)) == ["art_1"]
    monkeypatch.setattr(formex, "MAX_UNCOMPRESSED", len(padded))
    with pytest.raises(ParseError, match="of XML in all"):
        read_formex(hidden(padded))
    monkeypatch.setattr(formex, "MAX_MEMBER_SIZE", len(padded) - 1)
    with pytest.raises(ParseError, match=r"X\.tif unpacks to"):
        read_formex(hidden(padded))


def test_the_element_bound_holds_under_a_picture_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_xml, "MAX_ELEMENTS", 10)
    with pytest.raises(ParseError, match="elements, more than 10"):
        read_formex(hidden(act()))


def test_no_text_is_read_by_name_when_the_names_are_wrong(monkeypatch: pytest.MonkeyPatch) -> None:
    """The counts start again, so a tree still held would double the memory bound."""
    read: list[str] = []
    before: list[int] = []
    text, by_content = formex.FormexZip.text, formex._files_by_content

    def recorded_text(archive: formex.FormexZip, name: str, depth: int = 0) -> ET.Element:
        read.append(name)
        return text(archive, name, depth)

    def recorded_by_content(archive: formex.FormexZip, why: str) -> tuple[ET.Element, list[str]]:
        before.append(len(read))
        return by_content(archive, why)

    monkeypatch.setattr(formex.FormexZip, "text", recorded_text)
    monkeypatch.setattr(formex, "_files_by_content", recorded_by_content)
    files = {
        "X.doc.xml": sheet(("0001", "X.xml"), ("0001.0001", "Y.xml")),
        "X.xml": annex("0001.0001", "Annex text."),
        "Y.xml": act(),
    }
    assert paths(zipped(files)) == ["art_1", "anx_1"]
    assert (before, read) == ([0], ["Y.xml", "X.xml"])


def test_an_annex_as_the_act_that_its_start_does_not_show_is_refused() -> None:
    files = {
        "X.doc.xml": sheet(("0001", "X.xml")),
        "X.xml": f"<!--{'x' * 100_000}-->" + annex("0001.0001", "Annex text."),
    }
    with pytest.raises(ParseError, match="is an ANNEX file"):
        read_formex(zipped(files))


def test_what_an_act_under_a_wrong_name_includes_is_not_known() -> None:
    """The first number after the act's is its first annex, and not what it includes first."""
    including_act = act().replace("<ENACTING", '<INCL.ELEMENT FILEREF="Y.xml"/><ENACTING')
    files = {
        "X.doc.xml": sheet(("0001", "X.xml"), ("0001.0001", "Y.xml")),
        "X.xml": annex("0001.0001", "Annex text."),
        "Y.xml": including_act,
    }
    with pytest.raises(ParseError, match="names are on the wrong files, and none of them"):
        read_formex(zipped(files))


@pytest.mark.parametrize(
    ("listed", "files"),
    [
        # The sheet lists the annex twice, and the annex includes the third text.
        (["0001.0001", "0001.0001"], [annex("0001.0001.0001", "Included.")]),
        # Two texts with one number: which of them the annex includes is not known.
        (["0001.0001"], [annex("0001.0001.0001", word) for word in ("One.", "Two.")]),
        # A text that belongs to an annex 2, which is not there.
        (["0001.0001"], [annex("0001.0002.0001", "Of another annex.")]),
    ],
)
def test_wrong_names_with_a_number_in_doubt(listed: list[str], files: list[str]) -> None:
    names = ["Y.xml", "Z.xml"]
    body = zipped(
        {
            "X.doc.xml": sheet(("0001", "X.xml"), *zip(listed, names, strict=False)),
            "X.xml": including("0001.0001", "Q.xml"),
            "Y.xml": act(),
            **{f"{place}.xml": file for place, file in enumerate(files)},
        }
    )
    with pytest.raises(ParseError, match=r"order of its \d texts is not known"):
        read_formex(body)


def test_a_title_in_the_metadata_is_not_the_title_of_the_act() -> None:
    own = "<TITLE><TI><P>{}</P></TI></TITLE>"
    named = act().replace("</BIB.INSTANCE>", own.format("Of another act") + "</BIB.INSTANCE>")
    named = named.replace("<ENACTING", own.format("Its own title") + "<ENACTING")
    body = zipped({"X.doc.xml": sheet(("0001", "X.xml")), "X.xml": named})
    assert read_formex(body).title == "Its own title"


def test_what_was_read_by_name_is_not_counted_twice(monkeypatch: pytest.MonkeyPatch) -> None:
    files = {
        "X.doc.xml": sheet(("0001", "X.xml"), ("0001.0001", "Y.xml")),
        "X.xml": annex("0001.0001", "Annex text."),
        "Y.xml": act(),
    }
    elements = sum(_xml.count_elements(text.encode()) for text in files.values())
    monkeypatch.setattr(_xml, "MAX_ELEMENTS", elements)
    assert paths(zipped(files)) == ["art_1", "anx_1"]
    monkeypatch.setattr(_xml, "MAX_ELEMENTS", elements - 1)
    with pytest.raises(ParseError, match="elements, more than"):
        read_formex(zipped(files))


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('<?xml version="1.0"?><!DOCTYPE ACT [<!ENTITY a "b">]>' + act(), "neither XML nor"),
        (act().replace("In force.", '<!ENTITY a "b">'), "ENTITY"),
        (act().replace("In force.", "<!DOCTYPE a>"), "DOCTYPE"),
        (act().replace("In force.", "In\0force."), "NUL byte"),
        (act().replace("In force.", "<P>"), "not well-formed"),
    ],
)
def test_the_xml_refusals_hold_under_a_picture_name(text: str, message: str) -> None:
    with pytest.raises(ParseError, match=message):
        read_formex(hidden(text))


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-16-be"])
def test_utf_16_under_a_picture_name_is_refused(encoding: str) -> None:
    body = zipped(
        {
            "X.doc.xml": sheet(("0001", "X.xml")),
            "X.xml": PICTURE,
            "X.tif": act().encode(encoding),
        }
    )
    with pytest.raises(ParseError, match=r"X\.tif is neither XML nor a TIFF picture"):
        read_formex(body)


def test_two_members_of_one_name_are_refused_when_names_are_wrong() -> None:
    buffer = io.BytesIO(hidden(act()))
    with zipfile.ZipFile(buffer, "a") as archive, pytest.warns(UserWarning, match="Duplicate"):
        archive.writestr("X.tif", act().replace("In force.", "Not in force."))
    with pytest.raises(ParseError, match="two files named"):
        read_formex(buffer.getvalue())

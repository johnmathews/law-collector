"""The marks of what a later act deleted (W86).

A consolidated Formex file keeps a deleted passage with its whole text, between two processing
instructions: `<?CLG.MDFO ID="O1" IDREF="C1" ACTION="DELETED" ACTIVE.DOC="32025D1096" ...?>` and
`<?CLG.MDFC ID="C1" IDREF="O1"?>`. The files here have the shapes that 12,488 real ones have.
"""

import io
import itertools
import time
import zipfile

import pytest

from lawc.collectors.base import DELETED_KEY, ParseError, ReadsStoredText
from lawc.collectors.eu_cellar.formex import FormexText, read_formex
from lawc.collectors.registry import RegisteredSource
from lawc.runs.replay import fixtures_of

ACT = "32025D1096"
_ids = itertools.count(1)


def marked(inside: str, action: str = "DELETED", act: str = ACT, step: int = 1) -> str:
    """`inside` between the two marks of a change, made in the consolidation's `step`."""
    n = f"{step:03}001M{next(_ids):03}000"
    return (
        f'<?CLG.MDFO ID="O{n}" IDREF="C{n}" ACTION="{action}" LEVEL="STRUCTURE" '
        f'COMMAND="EXPLICIT" ACTIVE.DOC="{act}" ACTIVE.LOC="AR:1;PT:8" MOD.LEVEL="1"?>'
        f'{inside}<?CLG.MDFC ID="C{n}" IDREF="O{n}"?>'
    )


def put_in(inside: str, step: int, act: str = "32026R0001") -> str:
    return marked(inside, "INSERTED", act, step)


def consolidation(terms: str, annexes: str = "", *, about: str = "", language: str = "EN") -> bytes:
    files = {
        "CL.doc.xml": '<DOC><FMX><DOC.MAIN.PUB><REF.PHYS FILE="CL.xml"/></DOC.MAIN.PUB></FMX>'
        "</DOC>",
        "CL.xml": f"<CONS.ACT>{about}<CONS.DOC><BIB.INSTANCE>"
        f"<LG.DOC>{language}</LG.DOC></BIB.INSTANCE>"
        f"<ENACTING.TERMS>{terms}</ENACTING.TERMS>{annexes}</CONS.DOC></CONS.ACT>",
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return buffer.getvalue()


def article(number: int, body: str, heading: str = "") -> str:
    title = f"<STI.ART>{heading}</STI.ART>" if heading else ""
    return (
        f'<ARTICLE IDENTIFIER="{number:03}"><TI.ART>Article {number}</TI.ART>{title}'
        f"{body}</ARTICLE>"
    )


def alinea(text: str) -> str:
    return f"<ALINEA>{text}</ALINEA>"


def annex(number: str, contents: str) -> str:
    return (
        f"<CONS.ANNEX><TITLE><TI><P>ANNEX {number}</P></TI></TITLE>"
        f"<CONTENTS>{contents}</CONTENTS></CONS.ANNEX>"
    )


def texts(read: FormexText) -> dict[str, str]:
    return {p.path: p.text for p in read.units.provisions()}


def all_text(read: FormexText) -> str:
    return "\n".join(f"{p.heading or ''}\n{p.text}" for p in read.units.provisions())


def art_1(body: str) -> str:
    return texts(read_formex(consolidation(article(1, body))))["art_1"]


LINE = f"Deleted by {ACT}"
KEPT = article(1, alinea("Oil may be bought."))
GONE = article(5, alinea("Oil shall not be bought."), "Oil")


def test_a_deleted_article_is_a_line_that_names_the_act() -> None:
    read = read_formex(consolidation(KEPT + marked(GONE) + article(6, alinea("Gas."))))

    assert "shall not be bought" not in all_text(read)
    assert texts(read)["art_1"] == "Oil may be bought."
    assert texts(read)["art_5"] == LINE
    assert texts(read)["art_6"] == "Gas."


def test_the_reader_says_which_units_an_act_deleted() -> None:
    read = read_formex(
        consolidation(
            KEPT + marked(GONE) + marked(article(6, alinea("Gas.")), act="32020D0001"),
            annex("I", "<P>List.</P>") + marked(annex("II", "<P>Old list.</P>")),
        )
    )

    assert read.deleted == {"art_5": ACT, "art_6": "32020D0001", "anx_II": ACT}
    assert texts(read) == {
        "art_1": "Oil may be bought.",
        "art_5": LINE,
        "art_6": "Deleted by 32020D0001",
        "anx_I": "List.",
        "anx_II": LINE,
    }
    gone = read.units.provisions()[1]
    assert (gone.number, gone.heading) == ("5", None)


def test_a_number_that_is_in_use_again_is_the_article_in_force() -> None:
    new = put_in(article(5, alinea("Gas shall be sold.")), step=2)
    read = read_formex(consolidation(marked(GONE) + new))

    assert texts(read) == {"art_5": "Gas shall be sold."}
    assert read.deleted == {}


def test_an_article_that_another_one_quotes_is_only_text() -> None:
    quote = f"<P>It reads:</P><QUOT.S>{marked(GONE)}{article(6, alinea('Gas.'))}</QUOT.S>"
    read = read_formex(consolidation(article(1, alinea(quote))))

    assert texts(read)["art_1"] == "It reads:\nArticle 6\nGas."
    assert read.deleted == {}


def test_a_deleted_recital() -> None:
    recital = "<CONSID><NP><NO.P>({})</NO.P><TXT>{}</TXT></NP></CONSID>"
    read = read_formex(
        consolidation(f"{recital.format(1, 'Whereas.')}{marked(recital.format(2, 'Old.'))}{KEPT}")
    )

    assert texts(read)["rct_2"] == LINE
    assert read.deleted == {"rct_2": ACT}


def named_act(celex: str, title: str) -> str:
    """How `FAM.COMP` names an act that changed the law, with its whole title."""
    data = f"<NO.CELEX>{celex}</NO.CELEX><TITLE><TI><P>{title}</P></TI></TITLE>"
    return f"<GR.MOD.ACT><MOD.ACT><BIB.DATA>{data}</BIB.DATA></MOD.ACT></GR.MOD.ACT>"


NO = '<HT TYPE="SUP">o</HT>'
NAMED = [
    (
        (
            "EN",
            "32025D1096",
            "Council Decision (CFSP) 2025/1096 of 27 May 2025 amending Decision 1",
        ),
        ("Deleted by Council Decision (CFSP) 2025/1096", "32025D1096"),
    ),
    (
        ("NL", "32012R0792", "Uitvoeringsverordening (EU) nr. 792/2012 van de Commissie"),
        ("Geschrapt bij Uitvoeringsverordening (EU) nr. 792/2012", "32012R0792"),
    ),
    (
        ("DE", "32004L0027", "Richtlinie 2004/27/EG des Europäischen Parlaments"),
        ("Gestrichen durch Richtlinie 2004/27/EG", "32004L0027"),
    ),
    (
        ("FR", "376R2615", f"Règlement (CECA, CEE, Euratom) n{NO} 2615/76 du Conseil"),
        ("Supprimé par règlement (CECA, CEE, Euratom) no 2615/76", "31976R2615"),
    ),
    # The act's own number is the one in brackets, at the end of its title.
    (
        (
            "EN",
            "22026D0041",
            "Decision of the EEA Joint Committee No 225/2025 of 19 September 2025 amending "
            "Protocol 4 to the EEA Agreement, on rules of origin [2026/41]",
        ),
        ("Deleted by Decision of the EEA Joint Committee No 225/2025", "22026D0041"),
    ),
    (
        (
            "EN",
            "32015O0034",
            "Guideline (EU) 2016/64 of the European Central Bank of 18 November 2015 (ECB/2015/34)",
        ),
        ("Deleted by Guideline (EU) 2016/64", "32015O0034"),
    ),
    # Titles that do not give the act's own number: the CELEX number stands for it.
    (
        ("EN", "32015O0034", "Guideline amending Guideline (EU) 2015/510 (ECB/2015/35)"),
        ("Deleted by 32015O0034", "32015O0034"),
    ),
    (
        ("EN", "309D0530", "Commission Decision of 8 July 2009 amending Decision 2007/716/EC"),
        ("Deleted by 32009D0530", "32009D0530"),
    ),
    (
        ("EN", "32015R2446R(01)", "Corrigendum to Regulation (EU) 2015/2446 of 28 July 2015"),
        ("Deleted by Corrigendum to Regulation (EU) 2015/2446", "32015R2446R(01)"),
    ),
    (("EN", "12012J/TXT", "Treaty of accession"), ("Deleted by 12012J/TXT", "12012J/TXT")),
]


@pytest.mark.parametrize(("named", "shown"), NAMED, ids=lambda case: case[1])
def test_the_line_names_the_act_in_the_language_of_the_text(
    named: tuple[str, str, str], shown: tuple[str, str]
) -> None:
    language, celex, title = named
    other = named_act("32001R0001", "Regulation (EC) No 1/2001")
    about = f"<FAM.COMP>{other}{named_act(celex, title)}</FAM.COMP>"
    law = consolidation(KEPT + marked(GONE, act=celex), about=about, language=language)
    read = read_formex(law)

    assert (texts(read)["art_5"], read.deleted["art_5"]) == shown


def test_a_deletion_that_names_no_act() -> None:
    read = read_formex(consolidation(KEPT + marked(GONE, act="")))

    assert texts(read)["art_5"] == "Deleted"
    assert read.deleted == {"art_5": ""}


def test_an_article_without_a_number_leaves_no_line_and_no_gap_in_the_paths() -> None:
    nameless = "<ARTICLE><ALINEA>Oil.</ALINEA></ARTICLE>"
    before = read_formex(consolidation(nameless + nameless.replace("Oil", "Gas")))
    after = read_formex(consolidation(marked(nameless) + nameless.replace("Oil", "Gas")))

    assert list(texts(after)) == list(texts(before))[1:]
    assert after.deleted == {}


def test_a_whole_chapter_with_its_title_and_articles() -> None:
    chapter = f"<DIVISION><TITLE><TI><P>CHAPTER II</P></TI></TITLE>{GONE}</DIVISION>"
    read = read_formex(consolidation(KEPT + marked(chapter)))

    assert texts(read) == {"art_1": "Oil may be bought.", "art_5": LINE}
    assert read.deleted == {"art_5": ACT}


def test_an_article_whose_every_paragraph_is_deleted() -> None:
    read = read_formex(consolidation(KEPT + article(5, marked(alinea("Oil shall not be.")))))

    assert texts(read) == {"art_1": "Oil may be bought.", "art_5": LINE}
    assert read.deleted == {"art_5": ACT}


def test_a_title_that_stays_when_the_text_under_it_is_deleted() -> None:
    # annex II of 31998L0024
    title = "<TITLE><TI><P>ANNEX II</P></TI><STI><P>LIMIT VALUES</P></STI></TITLE>"
    values = marked("<P>Lead: 70</P>")
    read = read_formex(
        consolidation(
            KEPT + article(5, marked(alinea("Oil shall not be.")), "Oil"),
            f"<CONS.ANNEX>{title}<CONTENTS>{values}</CONTENTS></CONS.ANNEX>",
        )
    )

    found = {p.path: (p.heading, p.text) for p in read.units.provisions()}
    assert found["art_5"] == ("Oil", LINE)
    assert found["anx_II"] == ("ANNEX II LIMIT VALUES", LINE)
    assert read.deleted == {"art_5": ACT, "anx_II": ACT}


def test_a_deleted_paragraph_goes_with_its_number() -> None:
    one, two, three = (
        f"<PARAG><NO.PARAG>{n}.</NO.PARAG><ALINEA>{text}</ALINEA></PARAG>"
        for n, text in enumerate(("First.", "Second.", "Third."), start=1)
    )

    assert art_1(one + marked(two) + three) == "1. First.\n3. Third."


def test_words_in_a_sentence() -> None:
    assert (
        art_1(alinea(f"Oil {marked('and gas ')}may be <HT>bought</HT>{marked(', not sold')}."))
        == "Oil may be bought."
    )


def test_a_note() -> None:
    note = '<NOTE NOTE.ID="E1"><P>Until 2020.</P></NOTE>'
    words = marked('<P>MRL <QUOT.START CODE="2018"/>x<QUOT.END CODE="2019"/></P>')

    assert art_1(alinea(f"Oil.{marked(note)}")) == "Oil."
    assert art_1(alinea(f'Oil.<NOTE NOTE.ID="E1">{words}<P>Kept.</P></NOTE>')) == (
        "Oil.\nnote 1: Kept."
    )


def test_a_row_and_a_value_in_a_table() -> None:
    row = "<ROW><CELL COL='1'>{}</CELL><CELL COL='2'>{}</CELL></ROW>"
    table = (
        f"<TBL><CORPUS>{row.format('Lemons', marked('0,5') + '0,1')}"
        f"{marked(row.format('Limes', '0,2'))}</CORPUS></TBL>"
    )

    assert art_1(table) == "Lemons | 0,1"


def test_a_deletion_inside_other_changes_and_around_them() -> None:
    inner = marked("new and ", "REPLACED", "32016R0001") + marked("older ", act="32010R0001")

    assert art_1(alinea(f"Oil {marked(inner + 'gone ')}stays.")) == "Oil stays."
    outer = marked(f"replaced {marked('gone ')}text", "REPLACED")
    assert art_1(alinea(f"The {outer}.")) == "The replaced text."


@pytest.mark.parametrize("action", ["REPLACED", "INSERTED", "RENUMBERED", "REPEALED"])
def test_every_other_change_holds_the_text_in_force(action: str) -> None:
    assert art_1(alinea(marked("Oil may be bought.", action))) == "Oil may be bought."


def test_a_deletion_that_ends_outside_the_list_it_began_in() -> None:
    n = next(_ids)
    begin = f'<?CLG.MDFO IDREF="C{n}" ACTIVE.DOC="{ACT}" ACTION="DELETED" ID="O{n}"?>'
    end = f'<?CLG.MDFC IDREF="O{n}" ID="C{n}"?>'
    item = "<ITEM><NP><NO.P>({})</NO.P><TXT>{}</TXT></NP></ITEM>"

    # 32016R1199: the end stands behind the list; 32015R1862: the end stands inside an item
    behind = f"<LIST>{item.format('a', 'Stays.')}{begin}{item.format('b', 'Goes.')}</LIST>{end}"
    assert art_1(alinea(f"<P>Of:</P>{behind}<P>After.</P>")) == "Of:\n(a) Stays.\nAfter."
    half = f"<ITEM><NP><NO.P>(b)</NO.P>{end}<TXT>Stays.</TXT></NP></ITEM>"
    inside = f"<LIST>{begin}{item.format('a', 'Goes.')}{half}</LIST>"
    assert art_1(alinea(f"<P>Of:</P>{inside}")) == "Of:\nStays."


def _open_marks() -> tuple[str, str]:
    begin, _, end = marked("|").partition("|")
    return begin, end


BLOCKS = ["ALINEA", "PARAG", "GR.SEQ", "LIST", "ITEM", "NP", "P", "GR.ANNOTATION", "ROW", "CELL"]


@pytest.mark.parametrize("tag", BLOCKS)
def test_a_deletion_that_begins_in_an_element_and_ends_behind_it(tag: str) -> None:
    begin, end = _open_marks()
    block = f"<{tag}><CELL>Stays.{begin}Goes.</CELL></{tag}><P>Goes too.</P>{end}<P>After.</P>"

    assert art_1(f"<ALINEA>{block}</ALINEA>") == "Stays.\nAfter."


@pytest.mark.parametrize("tag", BLOCKS)
def test_a_deletion_that_begins_before_an_element_and_ends_in_it(tag: str) -> None:
    begin, end = _open_marks()
    block = f"<P>Before.</P>{begin}<P>Goes.</P><{tag}><CELL>Goes too.{end}Stays.</CELL></{tag}>"

    assert art_1(f"<ALINEA>{block}</ALINEA>") == "Before.\nStays."


def test_a_deletion_that_begins_in_a_unit_and_ends_behind_it() -> None:
    begin, end = _open_marks()
    first = article(1, f"{alinea('Stays.')}{begin}{alinea('Goes.')}")
    read = read_formex(consolidation(f"{first}{GONE}{end}{article(6, alinea('Gas.'))}"))

    assert texts(read) == {"art_1": "Stays.", "art_5": LINE, "art_6": "Gas."}
    assert read.deleted == {"art_5": ACT}


def test_a_deletion_that_ends_in_a_unit_leaves_the_rest_of_it_in_force() -> None:
    begin, end = _open_marks()
    second = article(6, f"{alinea('Goes.')}{end}{alinea('Gas.')}")
    read = read_formex(consolidation(f"{KEPT}{begin}{GONE}{second}"))

    assert texts(read) == {"art_1": "Oil may be bought.", "art_5": LINE, "art_6": "Gas."}
    assert read.deleted == {"art_5": ACT}


def test_a_mark_without_its_end_never_deletes_the_rest() -> None:
    begin = f'<?CLG.MDFO ID="O900" IDREF="C900" ACTION="DELETED" ACTIVE.DOC="{ACT}"?>'

    with pytest.raises(ParseError, match=r"deletion.*O900.*32025D1096"):
        read_formex(consolidation(KEPT + begin + GONE))


def test_an_end_without_a_beginning_changes_nothing() -> None:
    # 32008R0149 has one, of an insertion
    end = '<?CLG.MDFC ID="C014001M014000" IDREF="O014001M014000"?>'

    assert art_1(alinea(f"Oil {end}may be bought.")) == "Oil may be bought."


def test_an_empty_cell_keeps_the_columns_of_the_values() -> None:
    cells = "<CELL COL='1'>0110010</CELL><CELL COL='2'>Grapefruit</CELL>{}<CELL COL='5'>0,01</CELL>"
    empty = "<CELL COL='3'><IE/></CELL><CELL COL='4'/>"
    last = "<CELL COL='6'><IE/></CELL>"

    assert art_1(f"<TBL><CORPUS><ROW>{cells.format(empty)}{last}</ROW></CORPUS></TBL>") == (
        "0110010 | Grapefruit | | | 0,01"
    )


def test_a_row_under_a_cell_that_spans_rows() -> None:
    first = "<ROW><CELL COL='1' ROWSPAN='2'>Citrus</CELL><CELL COL='2'>a</CELL></ROW>"
    second = "<ROW><CELL COL='2'>b</CELL></ROW>"

    assert art_1(f"<TBL><CORPUS>{first}{second}</CORPUS></TBL>") == "Citrus | a\n| b"


# --- the order of the acts ---------------------------------------------------------------- #

NEW, OLDER = "32024D2557", "22012D0121"


def point(number: int, text: str) -> str:
    return f"<NP><NO.P>{number}.</NO.P><TXT>{text}</TXT></NP>"


def test_a_later_act_that_fills_the_place_of_a_deletion() -> None:
    # Protocol 37 to the EEA Agreement: points 30 and 31 deleted in 2012, a new 30 in 2024.
    new = marked(point(30, "Steering group."), "REPLACED", NEW, step=28)
    text = point(29, "Customs.") + marked(new + point(31, "Security."), act=OLDER, step=3)

    assert art_1(text + point(32, "Satellites.")) == (
        "29. Customs.\n30. Steering group.\n32. Satellites."
    )


@pytest.mark.parametrize("step", [3, 2], ids=["in the same step", "before it"])
def test_a_deletion_that_came_after_the_text(step: int) -> None:
    # 32001R0999: 2018/221 replaced a passage that the older 2017/625 deleted later, in 2019.
    replaced = marked("<P>Laboratories.</P>", "REPLACED", NEW, step)

    assert art_1(f"<P>Oil.</P>{marked(replaced, act=OLDER, step=3)}") == "Oil."


def test_acts_of_one_step_go_by_the_list_of_acts() -> None:
    """The first step of a consolidation can hold the acts of decades."""
    acts = f"{named_act(OLDER, 'Older')}{named_act(NEW, 'Newer')}"

    def read(inner: str, outer: str) -> str:
        text = marked(marked("<P>Gas.</P>", "INSERTED", inner), act=outer)
        law = consolidation(article(1, f"<P>Oil.</P>{text}"), about=f"<FAM.COMP>{acts}</FAM.COMP>")
        return texts(read_formex(law))["art_1"]

    assert read(OLDER, NEW) == "Oil."
    assert read(NEW, OLDER) == "Oil.\nGas."


def test_a_word_changed_in_a_passage_that_is_gone() -> None:
    # 32006R1907 in German: a corrigendum changes a word of a row deleted long before.
    word = marked("Naphtha", "REPLACED", "32006R1907R(12)", step=46)
    row = f"<ROW><CELL COL='1'>Gas; {word}</CELL><CELL COL='2'>649</CELL></ROW>"
    table = f"<TBL><CORPUS>{marked(row, step=5)}<ROW><CELL>Oil</CELL></ROW></CORPUS></TBL>"

    assert art_1(table) == "Oil"


def test_a_corrigendum_of_the_act_that_deleted_the_passage() -> None:
    # 32008R1333 in German: the rows are gone in the other languages, which need no corrigendum.
    corrected = marked("<P>E 315</P>", "REPLACED", f"{ACT}R(01)", step=24)
    read = read_formex(
        consolidation(article(1, f"<P>Oil.</P>{marked(corrected, step=23)}<P>Gas.</P>"))
    )

    assert texts(read)["art_1"] == "Oil.\nGas."
    assert [ACT in remark for remark in read.remarks] == [True]
    assert read_formex(consolidation(KEPT + marked(GONE))).remarks == []


def corrected_law(corrected: str, first: int | None, *acts: str) -> FormexText:
    """A passage deleted in step 3, with a corrigendum of `corrected` in it (step 7), an act that
    first changed the law in step `first`."""
    listed = "".join(named_act(act, "An act") for act in acts)
    text = marked(marked("<P>Gas.</P>", "INSERTED", f"{corrected}R(11)", step=7), step=3)
    other = article(2, marked("<P>Coal.</P>", "INSERTED", corrected, step=first or 1))
    law = article(1, f"<P>Oil.</P>{text}") + (other if first else "")
    return read_formex(consolidation(law, about=f"<FAM.COMP>{listed}</FAM.COMP>"))


@pytest.mark.parametrize(
    ("corrected", "first", "acts", "shown"),
    [
        (OLDER, 1, (OLDER, ACT), "Oil."),
        (ACT, None, (OLDER, ACT), "Oil."),
        (NEW, 5, (ACT, NEW), "Oil.\nGas."),
        (NEW, 3, (ACT, NEW), "Oil.\nGas."),
        (OLDER, 3, (OLDER, ACT), "Oil."),
        # The step wins over the list: it follows the date from which a change applies.
        (OLDER, 5, (OLDER, ACT), "Oil.\nGas."),
        (NEW, 2, (ACT, NEW), "Oil."),
    ],
    ids=[
        "an act of a step before",
        "the deleting act",
        "an act of a later step",
        "the same step, later in the list",
        "the same step, before it in the list",
        "a later step, before it in the list",
        "a step before, later in the list",
    ],
)
def test_a_corrigendum_counts_from_the_act_that_it_corrects(
    corrected: str, first: int | None, acts: tuple[str, ...], shown: str
) -> None:
    read = corrected_law(corrected, first, *acts)

    assert texts(read)["art_1"] == shown
    assert [remark.split(":")[0] for remark in read.remarks] == ["a corrigendum in a deletion"]
    assert f"{corrected}R(11)" in read.remarks[0]
    assert "ARTICLE 001" in read.remarks[0]


def test_appendix_5b_of_32017r0373() -> None:
    """The French text of 4 October 2026, cut down: the marks, the acts and their steps are real.
    2020/469 put the appendix in (step 1) and changed the law again in step 4; 2021/1338 deleted
    the appendix in step 3; step 7 is a corrigendum of 2020/469 for the deleted text."""
    acts = ["32020R0469", "32020R0469R(08)", "32020R0469R(11)", "32021R0665", "32021R1338"]
    listed = "".join(named_act(act, "Règlement (UE)") for act in acts)
    appendix = (
        '<?CLG.MDFO ID="O003001M079000" IDREF="C003001M079000" ACTION="DELETED" '
        'LEVEL="STRUCTURE" COMMAND="EXPLICIT" ACTIVE.DOC="32021R1338" '
        'ACTIVE.LOC="AR:1 .AND. AX:IV;PT:36" MOD.LEVEL="1"?>'
        '<?CLG.MDFO ID="O001001M053000" IDREF="C001001M053000" ACTION="INSERTED" '
        'LEVEL="STRUCTURE" COMMAND="EXPLICIT" ACTIVE.DOC="32020R0469" '
        'ACTIVE.LOC="AR:3;PT:6 .AND. AX:III;PT:5;PT:y" MOD.LEVEL="1"?>'
        '<?CLG.MDFO ID="O007004M152000" IDREF="C007004M152000" ACTION="INSERTED" '
        'LEVEL="STRUCTURE" COMMAND="EXPLICIT" ACTIVE.DOC="32020R0469R(11)" ACTIVE.LOC="TO" '
        'MOD.LEVEL="2"?>'
        "<CONS.ANNEX><TITLE><TI><P>Appendice 5B</P></TI><STI><P>Modèle pour comptes rendus en vol "
        "spéciaux (liaison montante)</P></STI></TITLE><CONTENTS><P>Clé:</P></CONTENTS></CONS.ANNEX>"
        '<?CLG.MDFC ID="C007004M152000" IDREF="O007004M152000"?>'
        '<?CLG.MDFC ID="C001001M053000" IDREF="O001001M053000"?>'
        '<?CLG.MDFC ID="C003001M079000" IDREF="O003001M079000"?>'
    )
    later = marked("<P>Gaz.</P>", "REPLACED", "32020R0469", step=4)
    read = read_formex(
        consolidation(
            article(1, later), appendix, about=f"<FAM.COMP>{listed}</FAM.COMP>", language="FR"
        )
    )

    assert "Modèle" not in all_text(read)
    assert list(read.deleted.values()) == ["32021R1338"]
    assert read.remarks == [
        "a corrigendum of an act with several steps in a deletion: O007004M152000 of "
        "32020R0469R(11), in O003001M079000 of 32021R1338"
    ]


@pytest.mark.parametrize(
    ("first", "acts"), [(5, (ACT,)), (None, (ACT, NEW))], ids=["not in the list", "no mark"]
)
def test_a_corrigendum_of_an_act_whose_place_is_not_known(
    first: int | None, acts: tuple[str, ...]
) -> None:
    read = corrected_law(NEW, first, *acts)

    assert texts(read)["art_1"] == "Oil."
    assert [remark.split(":")[0] for remark in read.remarks] == [
        "a corrigendum of an unknown act in a deletion"
    ]


@pytest.mark.parametrize(
    "terms",
    [
        marked(f"<P>{marked('Oil.', 'REPLACED', NEW, step=9)}</P>"),
        marked(point(1, marked("Oil.", "REPLACED", NEW, step=9))),
        marked(marked("<P>Oil.</P>", "REPLACED", NEW), act=OLDER).replace("001001M", "M"),
        marked("<P>Oil.</P>", "SUSPENDED"),
        marked("<P>Oil.</P>").replace(' ACTION="DELETED"', ""),
        marked("<P>Oil.</P>").replace("CLG.MDFO", "CLG.MDFX"),
        "<P>Oil.</P>".join(["<?CLG.MDFO?>", ""]),
    ],
    ids=["all but not level", "all but its number", "no step", "action", "none", "mark", "empty"],
)
def test_marks_that_leave_room_for_doubt_are_refused(terms: str) -> None:
    with pytest.raises(ParseError, match=r"deletion|mark"):
        read_formex(consolidation(KEPT + article(2, f"<P>Gas.</P>{terms}")))


def test_an_act_that_the_list_does_not_name_in_the_step_of_the_other() -> None:
    """Which of the two came first, nobody can say. In another step the step says it."""

    def read(inner: str, outer: str, step: int) -> tuple[str, list[str]]:
        text = marked(marked("<P>Gas.</P>", "INSERTED", inner, step), act=outer, step=3)
        about = f"<FAM.COMP>{named_act(NEW, 'An act')}</FAM.COMP>"
        found = read_formex(consolidation(article(1, f"<P>Oil.</P>{text}"), about=about))
        return texts(found)["art_1"], [remark.split(":")[0] for remark in found.remarks]

    assert read(NEW, OLDER, 4) == ("Oil.\nGas.", [])
    assert read(NEW, OLDER, 2) == ("Oil.", [])
    # It stays deleted, and a person is told.
    told = "a change in a deletion, by an act of that step that the file does not list"
    assert read(OLDER, NEW, 3) == ("Oil.", [told])
    assert read(OLDER, ACT, 3) == ("Oil.", [told]), "the list names neither of the two"
    assert read(OLDER, OLDER, 3) == ("Oil.", []), "one act is no doubt"
    assert read(OLDER, NEW, 2) == ("Oil.", []), "an earlier step is no doubt"
    assert read(OLDER, NEW, 4) == ("Oil.\nGas.", [])
    with pytest.raises(ParseError, match="which came first"):
        read(NEW, OLDER, 3)


def test_a_deletion_by_a_corrigendum_counts_from_the_act_that_it_corrects() -> None:
    """The corrigendum (step 7) corrects an act of step 3, and an act of step 5 put in text."""
    new = marked("<P>Gas.</P>", "INSERTED", NEW, step=5)
    gone = marked(new, act=f"{OLDER}R(02)", step=7)
    other = article(2, marked("<P>Coal.</P>", "INSERTED", OLDER, step=3))
    about = f"<FAM.COMP>{named_act(OLDER, 'Older')}{named_act(NEW, 'Newer')}</FAM.COMP>"
    law = consolidation(article(1, f"<P>Oil.</P>{gone}") + other, about=about)

    assert texts(read_formex(law))["art_1"] == "Oil.\nGas."


def test_later_acts_that_together_changed_all_of_a_deleted_passage() -> None:
    """One such act refuses the file. Of several, a person is told."""
    halves = [marked(half, "REPLACED", NEW, step=9) for half in ("Oil.", "Gas.")]
    both = "".join(f"<P>{half}</P>" for half in halves)
    read = read_formex(consolidation(KEPT + article(2, f"<P>Coal.</P>{marked(both)}")))
    part = read_formex(
        consolidation(KEPT + article(2, f"<P>Coal.</P>{marked(both + '<P>Wood.</P>')}"))
    )

    assert texts(read)["art_2"] == texts(part)["art_2"] == "Coal."
    assert [remark.split(":")[0] for remark in read.remarks] == [
        "later acts together changed all of a deletion"
    ]
    assert part.remarks == []


def test_marks_with_single_quotes() -> None:
    single = marked(GONE).replace('"', "'").replace("IDENTIFIER='005'", 'IDENTIFIER="005"')

    assert texts(read_formex(consolidation(KEPT + single)))["art_5"] == LINE


# --- which act, and when a unit is gone --------------------------------------------------- #


def test_the_act_that_deleted_the_text_first() -> None:
    # Article 116 of 32006L0112: its text went in 2009, and the rest of the article in 2022.
    body = marked(alinea("Oil shall not be."), act="32009L0047", step=8)
    first = read_formex(consolidation(KEPT + article(5, body, "Oil")))
    then = read_formex(
        consolidation(KEPT + marked(article(5, body, "Oil"), act="32022L0542", step=18))
    )

    assert first.deleted == then.deleted == {"art_5": "32009L0047"}


@pytest.mark.parametrize("steps", [(4, 7), (7, 4)])
def test_an_article_emptied_by_two_acts_names_the_last_in_time(steps: tuple[int, int]) -> None:
    one, two = (marked(alinea("Oil."), act=f"3201{step}R0001", step=step) for step in steps)

    assert read_formex(consolidation(KEPT + article(5, one + two))).deleted == {
        "art_5": "32017R0001"
    }


def test_an_article_with_a_picture_is_not_deleted() -> None:
    picture = '<P><INCL.ELEMENT FILEREF="map.tif" TYPE="TIFF"/></P>'

    for text in (marked("<P>Old.</P>") + picture, picture + marked("<P>Old.</P>")):
        assert read_formex(consolidation(KEPT + article(5, text))).deleted == {}


def test_a_recital_and_an_annex_emptied_from_inside() -> None:
    recital = f"<CONSID><NP><NO.P>(2)</NO.P><TXT>{marked('Old.')}</TXT></NP></CONSID>"
    begin, end = _open_marks()
    title = "<TITLE><TI><P>ANNEX II</P></TI></TITLE>"
    law = consolidation(recital + KEPT, f"{begin}<CONS.ANNEX>{title}{end}<CONTENTS/></CONS.ANNEX>")
    read = read_formex(law)

    assert texts(read) == {"rct_2": LINE, "art_1": "Oil may be bought.", "anx_II": LINE}
    assert read.deleted == {"rct_2": ACT, "anx_II": ACT}


def test_a_note_that_text_in_force_refers_to() -> None:
    # 32010D0413: the notes of a table stand in a passage that is gone, its cells are not.
    notes = "".join(f'<NOTE NOTE.ID="E{n}"><P>Note {n}{marked(" old")}.</P></NOTE>' for n in (1, 2))
    ref = '<NOTE NOTE.REF="E1"/>'
    text = f"{marked(f'<GR.NOTES>{notes}</GR.NOTES>')}<P>Oil{ref} and gas{ref}.</P>"

    assert art_1(text) == "Oil and gas.\nnote 1: Note 1."


def test_a_reference_with_words_of_its_own_keeps_them() -> None:
    # 32015R1998: its references hold the note's words, beside a note in a deletion.
    note = marked('<NOTE NOTE.ID="E1"><P>Note 1 old.</P></NOTE>')

    for words in ("<P>Note 1.</P>", "Note 1."):
        assert art_1(f'{note}<P>Oil<NOTE NOTE.REF="E1">{words}</NOTE>.</P>') == (
            "Oil.\nnote 1: Note 1."
        )


def test_an_included_file_that_is_deleted_as_a_whole() -> None:
    law = io.BytesIO(consolidation(article(1, '<INCL.ELEMENT FILEREF="in.xml"/>')))
    with zipfile.ZipFile(law, "a") as archive:
        archive.writestr("in.xml", marked("<GR.SEQ><P>Old.</P></GR.SEQ>"))

    with pytest.raises(ParseError, match="whole"):
        read_formex(law.getvalue())


# --- the paths ---------------------------------------------------------------------------- #


def protocols(*articles: str) -> bytes:
    """An agreement whose protocols each have their own articles."""
    parts = "".join(f"<CONS.DOC.GEN><CONTENTS>{a}</CONTENTS></CONS.DOC.GEN>" for a in articles)
    return consolidation("", parts)


def renumbered(kind: str, words: str, body: str, step: int = 1) -> str:
    """A unit whose number a later act gave, by a change inside its label."""
    number = marked(words, "REPLACED", NEW, step)
    return {
        "art": f"<ARTICLE><TI.ART>Article {number}</TI.ART>{alinea(body)}</ARTICLE>",
        "rct": f"<CONSID><NP><NO.P>{number}</NO.P><TXT>{body}</TXT></NP></CONSID>",
        "anx": f"<CONS.ANNEX><TITLE><TI><P>ANNEX {number}</P></TI></TITLE>"
        f"<CONTENTS><P>{body}</P></CONTENTS></CONS.ANNEX>",
    }[kind]


@pytest.mark.parametrize(
    ("kind", "words"),
    [("rct", "(5)"), ("art", "5"), ("anx", "5")],
    ids=["recital", "article", "annex"],
)
def test_a_unit_that_took_the_number_of_a_deleted_one(kind: str, words: str) -> None:
    # Recital 5 of 32006D0944 and Annex 5 of 42010X0630(04), once 6: the change of the number is
    # what says that the unit in force came after the deleted one.
    old = {
        "rct": "<CONSID><NP><NO.P>(5)</NO.P><TXT>Old.</TXT></NP></CONSID>",
        "art": article(5, alinea("Old.")),
        "anx": annex("5", "<P>Old.</P>"),
    }[kind]
    read = read_formex(consolidation(KEPT + marked(old) + renumbered(kind, words, "New.")))

    assert "New." in texts(read)[f"{kind}_5"]
    assert f"{kind}_5@2" not in texts(read)
    assert read.deleted == {}


def test_annex_iii_of_31970l0157() -> None:
    """Annexes III and IV went in step 12. Annex V, of step 10, became Annex IV in that step, and
    went in step 16, when a new Annex III came."""
    old = marked(annex("III", "<P>Model.</P>") + annex("IV", "<P>Model.</P>"), step=12)
    new = put_in(annex("III", "<P>Checks.</P>"), 16)
    fifth = marked(put_in(renumbered("anx", "IV", "Track.", 12), 10), step=16)
    read = read_formex(consolidation(KEPT, old + new + fifth))

    assert texts(read) == {"art_1": "Oil may be bought.", "anx_III": "Checks.", "anx_IV": LINE}


def test_a_new_number_moves_no_other_article() -> None:
    """Articles 3 and 4 went, 3 is in use again, and a later act made Article 5 number 4."""
    went = marked(article(3, alinea("Old 3.")), step=2) + marked(
        article(4, alinea("Old 4.")), step=2
    )
    again = put_in(article(3, alinea("New 3.")), 4)
    read = read_formex(consolidation(KEPT + went + again + renumbered("art", "4", "Was 5.", 6)))

    assert texts(read) == {
        "art_1": "Oil may be bought.",
        "art_3": "New 3.",
        "art_4": "Was 5.",
    }


def test_a_change_of_the_words_behind_the_number_gives_no_date() -> None:
    """Two annexes numbered I at one time stay two, whatever changed in the title of one."""
    old = marked(annex("I", "<P>Old.</P>"), step=2)
    words = marked("List of ports 5", "REPLACED", NEW, step=3)
    title = f"<TITLE><TI><P>ANNEX I</P><P>{words}</P></TI><STI><P>{words}</P></STI></TITLE>"
    new = f"<CONS.ANNEX>{title}<CONTENTS><P>New.</P></CONTENTS></CONS.ANNEX>"

    assert set(texts(read_formex(consolidation(KEPT, old + new)))) == {
        "art_1",
        "anx_I",
        "anx_I@2",
    }


type Life = tuple[int, int | None]
"""The steps in which an article came (0: it was there from the start) and went."""


def lived(number: int, life: Life) -> str:
    came, went = life
    text = article(number, alinea(f"Rule of step {came}."))
    if came:
        text = put_in(text, came)
    return text if went is None else marked(text, act=f"3202{went}R0001", step=went)


@pytest.mark.parametrize("places", [*itertools.product(["behind", "in front"], repeat=3)])
@pytest.mark.parametrize("number", [1, 2, 3])
def test_no_order_of_changes_moves_another_article(places: tuple[str, ...], number: int) -> None:
    """An article of the first protocol is deleted, put in again, deleted again, and so on."""
    three = "".join(lived(n, (0, None)) for n in (1, 2, 3))
    before = texts(read_formex(protocols(three, three, three)))
    path = f"art_{number}"
    others = {key: text for key, text in before.items() if key != path}
    lives: list[Life] = [(0, None)]
    changes = [change for place in places for change in ("gone", place)]
    for step, place in enumerate(changes, start=1):
        if place == "gone":
            lives = [(came, step if went is None else went) for came, went in lives]
        else:
            lives.insert(len(lives) if place == "behind" else 0, (step, None))
        first = "".join(
            "".join(lived(n, life) for life in lives) if n == number else lived(n, (0, None))
            for n in (1, 2, 3)
        )
        read = read_formex(protocols(first, three, three))
        found = texts(read)

        text = found.pop(path)
        assert found == others
        if place == "gone":
            assert read.deleted == {path: f"3202{step}R0001"}
        else:
            assert (text, read.deleted) == (f"Rule of step {step}.", {})


def test_two_articles_of_one_number_at_one_time_keep_their_paths() -> None:
    """Where the end of a protocol cannot be seen, a deletion moves nothing either."""
    one, two = article(2, alinea("Oil.")), article(2, alinea("Gas."))
    rest = article(2, alinea("Coal."))

    assert texts(read_formex(consolidation(one + two + rest))) == {
        "art_2": "Oil.",
        "art_2@2": "Gas.",
        "art_2@3": "Coal.",
    }
    assert texts(read_formex(consolidation(marked(one) + two + rest))) == {
        "art_2": LINE,
        "art_2@2": "Gas.",
        "art_2@3": "Coal.",
    }


# --- limits ------------------------------------------------------------------------------- #


@pytest.mark.parametrize("column", ["201", "999", "99999"])
def test_a_column_number_beyond_any_real_table_is_refused(column: str) -> None:
    # The widest of 179,387 stored files has 97 columns.
    row = f'<ROW><CELL COL="1">a</CELL><CELL COL="{column}">b</CELL></ROW>'

    with pytest.raises(ParseError, match="column"):
        art_1(f"<ALINEA><TBL><CORPUS>{row}</CORPUS></TBL></ALINEA>")


def test_elements_nested_beyond_any_real_file_are_refused() -> None:
    # The deepest of 179,387 stored files has 40 levels.
    deep = "<P>" * 300 + "x" + "</P>" * 300

    with pytest.raises(ParseError, match="nested"):
        read_formex(consolidation(marked(GONE) + article(1, alinea(deep))))


@pytest.mark.parametrize(
    "mark",
    [
        pytest.param("<?CLG.MDFOX ID='O1' ACTION='DELETED'?>", id="another opening"),
        pytest.param("<?CLG.MDFCX IDREF='O1'?>", id="another end"),
        pytest.param("<?CLG.MDF?>", id="no name"),
        pytest.param("<?CLG.MDFO ID='O1' ACTION='ERASED'?>", id="another action"),
        pytest.param("<?CLG.MDFO ID='O1'", id="without an end"),
        pytest.param(f"<?CLG.MDFC IDREF='{'O' * 3000}'?>", id="too long"),
        pytest.param(f"<?CLG.MDFO ID='{'O' * 100}' ACTION='DELETED'?>", id="with a long id"),
    ],
)
def test_a_mark_unlike_any_real_one_is_refused(mark: str) -> None:
    # The longest of 4.3 million marks has 249 characters, and an id 14.
    with pytest.raises(ParseError, match="mark"):
        read_formex(consolidation(article(1, f"<P>Oil.</P>{mark}")))


def test_an_act_with_a_longer_number_than_any_is_refused() -> None:
    with pytest.raises(ParseError, match="longer"):
        read_formex(consolidation(KEPT + marked(GONE, act="3" * 100)))


def test_more_articles_of_one_number_than_any_file_has_are_refused() -> None:
    many = "".join(article(5, f"<P>Oil {n}.</P>") for n in range(101))

    with pytest.raises(ParseError, match="102 units"):
        read_formex(consolidation(marked(GONE) + many)).units.provisions()
    assert read_formex(consolidation(KEPT + many)).units.provisions()


def opening(number: int, action: str = "DELETED", more: str = "") -> str:
    return f'<?CLG.MDFO ID="O001001M{number:06}" ACTION="{action}" ACTIVE.DOC="{ACT}"{more}?>'


def closing(number: int) -> str:
    return f'<?CLG.MDFC IDREF="O001001M{number:06}"?>'


OPEN = 40  # as many marks as may stand inside each other
SLOW = {
    "text in many deletions": (
        "".join(opening(n) for n in range(OPEN))
        + "<P>"
        + "a\n" * 100_000
        + "</P>"
        + "".join(closing(n) for n in range(OPEN))
    ),
    "many changes in many deletions": (
        "".join(opening(n, "DELETED" if n % 2 else "REPLACED") for n in range(OPEN - 1))
        + (opening(999, "REPLACED") + closing(999)) * 5_000
        + "".join(closing(n) for n in range(OPEN - 1))
    ),
    "long marks": (opening(1, more=" " + "a" * 380) + closing(1)) * 2_000,
}


@pytest.mark.parametrize("made", SLOW.values(), ids=SLOW.keys())
def test_marks_do_not_make_the_reader_slow(made: str) -> None:
    begin = time.process_time()
    read_formex(consolidation(KEPT + article(2, f"<P>Coal.</P>{made}")))
    assert time.process_time() - begin < 1.5


def test_more_marks_inside_each_other_than_any_file_has() -> None:
    # The deepest of 12,294 consolidated files has 10.
    marks = "".join(opening(n) for n in range(OPEN + 1))
    with pytest.raises(ParseError, match="inside each other"):
        read_formex(consolidation(KEPT + marks + "".join(closing(n) for n in range(OPEN + 1))))


def test_the_corrigenda_of_an_act_of_many_steps_do_not_make_the_reader_slow() -> None:
    steps = "".join(
        marked("<P>a</P>", "INSERTED", OLDER, step=n) for n in range(1, 900) for _ in "ab"
    )
    fixes = "".join(
        marked(marked("<P>b</P>", "INSERTED", f"{OLDER}R(01)", step=950), step=940)
        for _ in range(3_000)
    )
    about = f"<FAM.COMP>{named_act(OLDER, 'Older')}{named_act(ACT, 'An act')}</FAM.COMP>"
    law = consolidation(article(1, steps + fixes), about=about)
    began = time.process_time()
    read_formex(law)
    assert time.process_time() - began < 3


def test_a_mark_that_is_too_long_says_so() -> None:
    long = marked("<P>Oil.</P>").replace("AR:1;PT:8", "AR:1;" * 200)
    with pytest.raises(ParseError, match="has a mark of more than 500 characters"):
        read_formex(consolidation(KEPT + article(2, long)))


def test_marks_without_an_end_do_not_make_the_reader_slow() -> None:
    body = consolidation(article(1, "<P>" + "<?CLG.MDFO " * 400_000 + "</P>"))
    begun = time.process_time()

    with pytest.raises(ParseError):
        read_formex(body)

    assert time.process_time() - begun < 5


def test_a_document_names_only_the_first_of_many_corrigenda() -> None:
    gone = marked(marked("<P>E 315</P>", "REPLACED", f"{ACT}R(01)", step=24), step=23)
    read = read_formex(consolidation(article(1, f"<P>Oil.</P>{gone * 60}")))

    assert len(read.remarks) == 21
    assert read.remarks[-1] == "a corrigendum in a deletion: 40 more"


# --- in the document ---------------------------------------------------------------------- #


def test_the_stored_file_reads_as_the_document(
    eu_cellar: RegisteredSource,
) -> None:
    """`stored_provisions` has no reference to go by, and must agree with `parse`."""
    collector = eu_cellar.create()
    assert isinstance(collector, ReadsStoredText)
    for fixture in fixtures_of(eu_cellar):
        if fixture.name in {"feed_page", "wrong_language"}:
            continue
        raw = fixture.raw_snapshot()
        document = collector.parse(raw)
        assert tuple(collector.stored_provisions(raw.body)) == document.provisions
        consolidated = document.expression.source_format == "formex" and document.work.type == (
            "act_consolidated"
        )
        assert (DELETED_KEY in document.expression.metadata) == consolidated, fixture.name


def test_a_stored_file_without_a_text_is_refused_as_in_the_document(
    eu_cellar: RegisteredSource,
) -> None:
    collector = eu_cellar.create()
    assert isinstance(collector, ReadsStoredText)
    with pytest.raises(ParseError, match="no text"):
        collector.stored_provisions(consolidation(""))

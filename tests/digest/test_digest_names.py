"""What the email calls a document, and where its link goes."""

from datetime import date

import pytest

from lawc.collectors.nl_op.publication import AUTHENTIC_URL
from lawc.collectors.registry import Registry
from lawc.digest.names import NAMERS, OP_PAGE, Named, has_id, law_of, named, short, without_ids

ID = "b52403d1-f4aa-11f1-a9c0-01aa75ed71a1"
PESTICIDES = (
    "Regulation (EC) No 396/2005 of the European Parliament and of the Council of 23 February 2005 "
    "on maximum residue levels of pesticides in or on food and feed of plant and animal origin "
    "and amending Council Directive 91/414/EEC"
)
EUR_LEX = "https://eur-lex.europa.eu/legal-content/EN/ALL/?uri="


@pytest.mark.parametrize(
    ("document", "expected"),
    [
        (
            "/hmrc-internal-manuals/capital-gains-manual/cg56466",
            Named(
                "hmrc-internal-manuals/capital-gains-manual/cg56466",
                "https://www.gov.uk/hmrc-internal-manuals/capital-gains-manual/cg56466",
            ),
        ),
        (
            "https://assets.publishing.service.gov.uk/media/5a7f0c/caf%C3%A9_rules.pdf",
            Named(
                "caf\u00e9_rules.pdf",
                "https://assets.publishing.service.gov.uk/media/5a7f0c/caf%C3%A9_rules.pdf",
                shown=False,
            ),
        ),
    ],
)
def test_a_page_of_govuk_has_its_path_and_a_file_its_name(document: str, expected: Named) -> None:
    assert named("uk_govuk", document) == expected


@pytest.mark.parametrize(
    ("document", "title", "name", "url"),
    [
        ("prin2a", "PRIN 2A The Consumer Duty", "PRIN 2A The Consumer Duty", "prin2a"),
        ("prin2a", None, "FCA Handbook, PRIN2A", "prin2a"),
        ("s17c122", "MAR 2016/1052", "MAR 2016/1052", ""),
        ("s17c122", None, "A technical standard of the FCA", ""),
        ("glossary", None, "The FCA's glossary", ""),
    ],
)
def test_a_chapter_of_the_fca_has_the_name_of_its_list(
    document: str, title: str | None, name: str, url: str
) -> None:
    page = f"https://handbook.fca.org.uk/handbook/{url}" if url else ""
    assert named("uk_fca_handbook", document, title=title) == Named(name, page)


def test_every_source_we_collect_has_names_and_links() -> None:
    registry = Registry.discover()
    assert {source.key for source in registry.enabled()} <= NAMERS.keys()
    assert NAMERS.keys() <= {source.key for source in registry}
    assert OP_PAGE == AUTHENTIC_URL


@pytest.mark.parametrize(
    ("law", "number", "title", "name", "about"),
    [
        (
            "consolidated:32005R0396",
            "02005R0396-20270129",
            PESTICIDES,
            "Regulation (EC) No 396/2005 (32005R0396)",
            "on maximum residue levels of pesticides in or on food and feed of plant and animal "
            "origin…",
        ),
        (
            ID,
            "32014R0651",
            "Commission Regulation (EU) No 651/2014 of 17 June 2014 declaring some aid compatible",
            "Commission Regulation (EU) No 651/2014 (32014R0651)",
            "declaring some aid compatible",
        ),
        (ID, "32005L0036", "Directive 2005/36/EC of the Council", "Directive 2005/36/EC", ""),
        (ID, "52023AE3514", "Opinion of the Committee", "Opinion of the Committee", ""),
        # No number of another act is taken for its own.
        (ID, "52023AE1", "Report of 1 May 2023 on Regulation 1/2003 of", "Report of 1 May", ""),
        # Without a title: its number in words only where all acts are numbered in one way.
        (ID, "32027R0012", None, "Regulation 2027/12 (32027R0012)", ""),
        (ID, "32005L0036", None, "Directive 32005L0036", ""),
        (ID, "C/2024/1581", None, "EU document C/2024/1581", ""),
    ],
)
def test_an_eu_act_has_its_number_and_subject(
    law: str, number: str, title: str | None, name: str, about: str
) -> None:
    found = named("eu_cellar", law, number, title)
    assert found.name.startswith(name) and found.shown
    assert found.about == about
    celex = "32005R0396" if law.startswith("consolidated:") else number.replace("/", "%2F")
    assert found.url == f"{EUR_LEX}CELEX:{celex}"


def test_an_eu_act_without_a_number_has_only_a_link() -> None:
    found = named("eu_cellar", ID)
    assert found == Named("An EU document without a number", f"{EUR_LEX}CELLAR:{ID}", shown=False)
    assert named("eu_cellar", ID, None, "A title").name == "A title"


@pytest.mark.parametrize(
    ("document", "name"),
    [
        ("stcrt-2026-46054", "Staatscourant 2026, 46054"),
        ("stb-2026-495", "Staatsblad 2026, 495"),
        ("trb-2026-7-n1", "Tractatenblad 2026, 7-n1"),
        ("kst-35334-489", "Kamerstuk 35334, 489"),
        ("kst-36800-XIV-5", "Kamerstuk 36800-XIV, 5"),
        ("h-tk-20262027-12-3", "Handelingen 2026-2027, 12-3"),
        ("ah-tk-20262027-995", "Kamervragen (Aanhangsel) 2026-2027, 995"),
        ("kv-tk-2026Z29284", "Kamervragen zonder antwoord 2026Z29284"),
        ("new-2026-1", "new-2026-1"),
    ],
)
def test_a_dutch_publication_has_the_name_of_its_series(document: str, name: str) -> None:
    found = named("nl_op", document)
    assert found == Named(name, f"https://zoek.officielebekendmakingen.nl/{document}.html")
    assert named("nl_op", document, None, "Over iets").about == "Over iets"


def test_a_dutch_law_has_its_title() -> None:
    url = "https://wetten.overheid.nl/BWBR0030197"
    assert named("nl_bwb", "BWBR0030197") == Named("Dutch law BWBR0030197", url)
    assert named("nl_bwb", "BWBR0030197", None, "Wet X") == Named("Wet X (BWBR0030197)", url)


def test_the_id_of_a_version_says_its_law() -> None:
    law = "BWBR0030197"
    assert law_of("nl_bwb", f"{law}_2011-07-01_0") == (law, None, date(2011, 7, 1))
    assert law_of("nl_bwb", f"{law}_2011-13-01_0") == (law, None, None)
    assert law_of("nl_bwb", law) == (law, None, None)
    assert law_of("eu_cellar", f"{ID}.nl") == (ID, "nl", None)
    assert law_of("eu_cellar", ID) == (ID, None, None)
    assert law_of("nl_op", "stcrt-2026-46054") == ("stcrt-2026-46054", None, None)


def test_an_id_from_outside_cannot_leave_its_place() -> None:
    bad = 'a"><b>/../x?y=1&z\n'
    for source in ("nl_bwb", "nl_op", "eu_cellar"):
        found = named(source, bad, '3/?#&"<')
        tail = found.url.removeprefix(EUR_LEX).removeprefix("https://")
        assert not set(tail.replace(".html", "")) & set('"<>?&#\n ')
        assert "\n" not in found.name
    assert named("other", f"{ID}.nl") == Named("a document without a number")


def test_ids_for_machines_are_taken_out_and_long_texts_cut() -> None:
    assert without_ids(f"run of {ID}.nl, {ID.upper()}") == (
        "run of a document without a number, a document without a number"
    )
    assert has_id(f"x{ID}") and not has_id("32005R0396 stcrt-2026-46054")
    assert short("one two  three", 9) == "one two…" and short("one\ntwo", 9) == "one two"
    assert len(short("x" * 50, 9)) == 9

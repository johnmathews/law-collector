"""The class of a change: real pairs of Dutch law, made-up pairs in the other languages, and
what must never be called formatting or punctuation (issue #95).

A Dutch pair with a law's number in its id is real: the change was published between 23 December
2026 and 1 January 2027. `test_the_gdpr_as_corrected_is_all_text` compares two recorded files.
"""

import json
from pathlib import Path

import pytest
from hypothesis import given
from hypothesis import strategies as st

import lawc.collectors.eu_cellar
from lawc.pipeline import ChangeOp, ProvisionItem, align
from lawc.pipeline.classify import MAX_LENGTH, ChangeClass, classify

SMALL = {ChangeClass.FORMATTING, ChangeClass.PUNCTUATION}
EU_FIXTURES = Path(lawc.collectors.eu_cellar.__file__).parent / "fixtures"


def item(text: str, heading: str | None = None, number: str = "1") -> ProvisionItem:
    return ProvisionItem.of(
        path=f"art{number}", ordinal=0, number=number, heading=heading, text=text
    )


def modified(old: str, new: str) -> ChangeClass | None:
    return classify(ChangeOp.MODIFIED, item(old), item(new), correction=False)


def heading(old: str | None, new: str | None) -> ChangeClass | None:
    text = "De minister stelt regels."
    return classify(ChangeOp.MODIFIED, item(text, old), item(text, new), correction=False)


# --- the kind of event decides ---------------------------------------------------------- #


def test_an_added_and_a_removed_provision_have_their_own_class() -> None:
    assert classify("added", None, item("Nieuw."), correction=False) is ChangeClass.ADDED
    assert classify("removed", item("Oud."), None, correction=False) is ChangeClass.REMOVED


def test_the_same_text_under_another_number_is_moved() -> None:
    text = "Dit hoofdstuk is niet van toepassing op kredietrente."
    old, new = item(text, number="27quater"), item(text, number="27quinquies")
    assert classify("renumbered", old, new, correction=False) is ChangeClass.MOVED


def test_a_moved_provision_with_another_text_has_the_class_of_its_text() -> None:
    old = item("Een boete van ten hoogste € 5.278.", number="3")
    higher = item("Een boete van ten hoogste € 5.514.", number="4")
    assert classify("renumbered", old, higher, correction=False) is ChangeClass.FIGURES


@pytest.mark.parametrize("kind", ["renumbered", "modified"])
def test_a_new_number_is_not_hidden_behind_a_small_change(kind: str) -> None:
    old = item("Als „klein gevaarlijk afval”.", number="3")
    new = item("Als “klein gevaarlijk afval”.", number="4")
    assert classify(kind, old, new, correction=False) is ChangeClass.TEXT


@pytest.mark.parametrize("kind", ["added", "removed", "modified", "renumbered"])
def test_a_correction_is_known_by_its_mark_alone(kind: str) -> None:
    old, new = item("De boete is € 100."), item("De boete is € 900.")
    assert classify(kind, old, new, correction=True) is ChangeClass.CORRECTION


@pytest.mark.parametrize("correction", [True, False])
@pytest.mark.parametrize("kind", ["withdrawn", "state_changed", "unchanged", ""])
def test_a_kind_without_rules_has_no_class(kind: str, correction: bool) -> None:
    assert classify(kind, item("Oud."), item("Nieuw."), correction=correction) is None
    assert classify(kind, None, None, correction=correction) is None


@pytest.mark.parametrize("kind", ["modified", "renumbered"])
def test_a_change_without_a_before_or_an_after_is_text(kind: str) -> None:
    assert classify(kind, None, item("Nieuw."), correction=False) is ChangeClass.TEXT
    assert classify(kind, item("Oud."), None, correction=False) is ChangeClass.TEXT


# --- repealed --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "new",
    [
        "Vervallen",  # BWBR0041330
        "Vervallen.",
        "[Vervallen]",
        "(deleted)",
        "Repealed.",
        "(aufgehoben)",
        "(weggefallen)",
        "(abrogé)",
        "Deleted by Council Decision 2013/760/CFSP",  # the line of eu_cellar
        "Geschrapt bij Besluit 2013/760/GBVB van de Raad",
        "Gestrichen durch Beschluss 2013/760/GASP des Rates",
        "Supprimé par la décision 2013/760/PESC du Conseil",
    ],
)
def test_an_article_that_only_says_it_is_gone_is_repealed(new: str) -> None:
    assert modified("De minister stelt regels.", new) is ChangeClass.REPEALED


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("Vervallen", "De minister stelt regels."),  # it came back
        ("Vervallen", "Vervallen."),
        (
            "1 De minister stelt regels.\n2 Hij meldt dat.",
            "1 De minister stelt regels.\n2 Vervallen",
        ),
        ("De regeling geldt.", "Deze regeling vervalt op een bij besluit te bepalen tijdstip."),
        ("De minister stelt regels.", "Gereserveerd"),
    ],
)
def test_other_texts_about_an_end_are_not_repealed(old: str, new: str) -> None:
    assert modified(old, new) is not ChangeClass.REPEALED


# --- figures and references ------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("old", "new"),
    [
        pytest.param(
            "meer bedraagt dan € 146.011 of meer dan € 184.633.",
            "meer bedraagt dan € 119.122 of meer dan € 158.748.",
            id="BWBR0018451-amount",
        ),
        pytest.param(
            "vervalt met ingang van 1 januari 2027.",
            "vervalt met ingang van 1 januari 2028.",
            id="BWBR0038995-date",
        ),
        pytest.param(
            "5 procent per 1 juli 2009: 8 procent per jaar",
            "5 procent per 1 januari 2027: 9 procent per jaar",
            id="BWBR0015711-month",
        ),
        pytest.param(
            "in artikel 18.15, eerste lid, in totaal minder dan 100 werknemers heeft",
            "in artikel 18.15, eerste lid, in totaal minder dan 250 werknemers heeft",
            id="BWBR0041330-number-after-a-reference",
        ),
        pytest.param(
            "bedraagt 7,4% van de boekwaarde",
            "bedraagt 7,2% van de boekwaarde",
            id="BWBR0049111-percentage",
        ),
        ("a factor of 1.5 applies", "a factor of 15 applies"),
        ("a factor of 1.5 applies", "a factor of 1,5 applies"),
        ("persons under 18 years", "persons under 21 years"),
        ("onder 18 jaar", "onder 21 jaar"),
        ("as referred to in Article 3, 5 years", "as referred to in Article 3, 6 years"),
        ("before 1 May 2027", "before 1 June 2027"),
        ("innerhalb von 14 Tagen", "innerhalb von 30 Tagen"),
        ("une amende de 500 euros", "une amende de 750 euros"),
        ("bedoeld in artikel 3. 500 stuks", "bedoeld in artikel 3. 600 stuks"),
        ("bedoeld in het eerste lid. 500 stuks", "bedoeld in het eerste lid. 600 stuks"),
        ("bedoeld in artikel 3 ten hoogste 5 stuks", "bedoeld in artikel 4 ten hoogste 6 stuks"),
    ],
)
def test_only_numbers_changed(old: str, new: str) -> None:
    assert modified(old, new) is ChangeClass.FIGURES


@pytest.mark.parametrize(
    ("old", "new"),
    [
        pytest.param(
            "bedoeld in artikel 2 van de Politiewet 1993.",
            "bedoeld in artikel 3 van de Politiewet 2012.",
            id="BWBR0031558",
        ),
        pytest.param(
            "bedoeld in de artikelen 4.1346 tot en met 4.1350, gelden niet",
            "bedoeld in de artikelen 4.1346 tot en met 4.1349a, gelden niet",
            id="BWBR0041330",
        ),
        pytest.param(
            "als bedoeld in artikel 8b.9 van de Regeling houders van dieren",
            "als bedoeld in artikel 5b.73k van de Regeling houders van dieren",
            id="BWBR0035238",
        ),
        pytest.param(
            "onder a, onder 7°, van het besluit",
            "onder a, onder 8°, van het besluit",
            id="BWBR0041278",
        ),
        ("pursuant to Article 9(2)", "pursuant to Article 9(3)"),
        ("Regulation (EU) No 1224/2009", "Regulation (EU) No 1005/2008"),
        ("gemäß Art. 5 Abs. 2", "gemäß Art. 6 Abs. 3"),
        ("visé à l'article 5, point 2", "visé à l'article 6, point 3"),
        ("(Stb. 2012, 432)", "(Stb. 2013, 15)"),
        ("de artikelen 3 t/m 5 gelden", "de artikelen 3 t/m 6 gelden"),
    ],
)
def test_only_references_changed(old: str, new: str) -> None:
    assert modified(old, new) is ChangeClass.REFERENCE


# --- formatting and punctuation --------------------------------------------------------- #


@pytest.mark.parametrize(
    ("old", "new"),
    [
        pytest.param(
            "beschouwd als „klein gevaarlijk afval” als bedoeld",
            "beschouwd als 'klein gevaarlijk afval' als bedoeld",
            id="BWBV0001441",
        ),
        ("the “controller”", 'the "controller"'),
        ("les « données »", "les “données”"),
        ("die „Daten“", "die »Daten«"),
        ("the controller\u2019s duty", "the controller's duty"),
        ("de jaren 2020\u20132024", "de jaren 2020-2024"),
        ("omvat:\n\u2013 het register", "omvat:\n- het register"),
        ("omvat:\n• het register", "omvat:\n- het register"),
        ("het volume bij 15 °C", "het volume bij 15°C"),
        ("een tarief van 5 %", "een tarief van 5%"),
        ("€ 5", "€5"),
        ("Article 5 (2)", "Article 5(2)"),
        ("les données ; elles", "les données; elles"),
        ("(ter inzage )", "(ter inzage)"),
    ],
)
def test_only_the_look_changed(old: str, new: str) -> None:
    assert modified(old, new) is modified(new, old) is ChangeClass.FORMATTING


@pytest.mark.parametrize(
    ("old", "new"),
    [
        pytest.param(
            "j. ondersteuning van het ministerie.\nk. het behandelen van geschillen",
            "j. ondersteuning van het ministerie;\nk. het behandelen van geschillen",
            id="BWBR0051453",
        ),
        ("a. het register,\nb. de minister", "a. het register;\nb. de minister"),
        ("b. het register;\n2 De minister meldt", "b. het register.\n2 De minister meldt"),
        ("De minister stelt regels", "De minister stelt regels."),
        ("In this Act\n(a) “ship” means", "In this Act\n(a) “ship” means."),
        (
            "In deze wet wordt verstaan onder\na. schip",
            "In deze wet wordt verstaan onder:\na. schip",
        ),
    ],
)
def test_only_a_mark_at_the_end_of_a_line_changed(old: str, new: str) -> None:
    assert modified(old, new) is modified(new, old) is ChangeClass.PUNCTUATION


def test_marks_in_a_heading() -> None:
    old = "(melding lozing op een oppervlaktewaterlichaam)"  # BWBR0041330
    assert heading(old, old.replace("melding", "melding:")) is ChangeClass.PUNCTUATION
    assert heading("Definities.", "Definities") is ChangeClass.PUNCTUATION
    assert heading("“Ship”", '"Ship"') is ChangeClass.FORMATTING
    assert heading("Tarief 2026", "Tarief 2027") is ChangeClass.FIGURES
    assert heading(None, "Definities") is heading("Definities", None) is ChangeClass.TEXT
    assert heading("Verbod, uitzondering", "Verbod uitzondering") is ChangeClass.TEXT


def test_a_mark_and_the_look_together_are_punctuation() -> None:
    assert modified("De “minister” meldt", 'De "minister" meldt.') is ChangeClass.PUNCTUATION


# --- what is never called small --------------------------------------------------------- #

NEVER_SMALL = [
    # numbers, dates and amounts
    ("1.5", "15"),
    ("een factor 1,5", "een factor 1, 5"),
    ("10 000 euro", "10000 euro"),
    ("-5 °C", "5 °C"),
    ("5 - 3", "5 3"),
    ("- 5 graden", "• 5 graden"),
    ("een hoek van 5'", 'een hoek van 5"'),
    ("m2", "m²"),
    ("5mg", "5kg"),
    ("12:30", "12.30"),
    ("zes jaren", "zeven jaren"),
    # references
    ("onderdeel 1.a", "onderdeel 1. a"),
    ("artikel 5, derde lid", "artikel 5, vierde lid"),
    ("Annex IV", "Annex VI"),
    ("artikel 5/6", "artikel 5-6"),
    # negations, modal verbs and conjunctions
    ("De minister kan niet weigeren", "De minister kan weigeren"),
    ("The controller may notify", "The controller shall notify"),
    ("Der Betreiber darf melden", "Der Betreiber muss melden"),
    ("L'exploitant ne peut notifier", "L'exploitant peut notifier"),
    ("schepen en voertuigen", "schepen of voertuigen"),
    # commas and other marks inside a sentence
    ("de schepen die varen", "de schepen, die varen"),
    ("bij besluit of en zo ja, welke", "bij besluit of, en zo ja, welke"),  # BWBR0041313
    ("artikel 11, tweede lid wordt", "artikel 11, tweede lid, wordt"),  # BWBR0004471
    ("De minister beslist. Tenzij hij", "De minister beslist, tenzij hij"),
    ("het register; de minister", "het register, de minister"),
    ("het register: de minister", "het register de minister"),
    ("De minister beslist?", "De minister beslist."),
    ("en/of", "en of"),
    ("bedrag(en)", "bedrag (en)"),
    ("de „schepen”", "de schepen"),
    ("het (oude) schip", "het oude schip"),
    # list marks and the lines of a list
    ("a. schip\nb. boot", "a. schip\nc. boot"),
    ("1. schip\n3. boot", "1. schip\n2. boot"),
    ("(1) schip", "(2) schip"),
    ("a. schip;\nb. boot", "a) schip;\nb. boot"),
    ("b. een boot,\ndie vaart", "b. een boot, die vaart"),
    ("b. een boot\ndie vaart", "b. een boot.\ndie vaart"),
    ("Het is verboden\na. te varen", "Het is verboden.\na. te varen"),
    ("h. schip\ni. boot", "h. schip:\ni. boot"),
    ("a. schip\nb. boot", "a. schip:\nb. boot"),
    ("a. schip | 5\nb. boot", "a. schip 5\nb. boot"),
    # a word that becomes another word, a capital, a hyphen
    ("the form", "the from"),
    ("Volkshuivesting", "Volkshuisvesting"),  # BWBR0051453, a typo: no class without a dictionary
    ("bij de Wet", "bij de wet"),
    ("bij de minister", "bij de Minister"),  # BWBR0035248
    ("wenn sie melden", "wenn Sie melden"),
    ("een ieder", "eenieder"),  # BWBR0041313
    ("olie-afgifteboekje", "olieafgifteboekje"),  # BWBV0001441
    ("niet-ingezetenen", "niet ingezetenen"),
    ("re-sign", "resign"),
    ("werkgever - werknemer", "werkgever-werknemer"),
    ("5% - 3%", "5% -3%"),
    ("5% + 3%", "5% +3%"),
    ("in- en uitvoer", "in en uitvoer"),
]


@pytest.mark.parametrize(("old", "new"), NEVER_SMALL)
def test_what_can_matter_is_never_formatting_or_punctuation(old: str, new: str) -> None:
    around = "De regels gelden voor {} in dit besluit."
    for before, after in ((old, new), (around.format(old), around.format(new))):
        assert modified(before, after) not in SMALL
        assert modified(after, before) not in SMALL


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("1 Het mandaat", "Het mandaat"),  # BWBR0051453: the mark of a paragraph
        ("tekst\n6.1\nDienstjaren", "tekst\n7.1\nDienstjaren"),  # BWBR0048382
        ("artikelen 4.403 en 4.1026", "artikelen 4.403, 4.555 en 4.1026"),  # BWBR0044923
        ("een dosis van 5mg", "een dosis van 5kg"),
        ("5 5 2027", "5 mei 2027"),
    ],
)
def test_a_number_that_is_more_than_a_changed_figure_is_text(old: str, new: str) -> None:
    assert modified(old, new) is modified(new, old) is ChangeClass.TEXT


SENTENCE = (
    "1 De minister kan, op aanvraag van de houder, binnen 14 dagen besluiten tot opheffing "
    "van het verbod, bedoeld in artikel 3, eerste lid; hij weigert niet dan na overleg."
)


@given(at=st.integers(0, len(SENTENCE) - 1), put=st.sampled_from(["", *"aZ05,;:.-/ \n'("]))
def test_no_single_edit_inside_a_sentence_is_punctuation(at: int, put: str) -> None:
    """One sign replaced or taken out anywhere before the last one: a small class only for a
    space beside a mark."""
    edited = f"{SENTENCE[:at]}{put}{SENTENCE[at + 1 :]}"
    found = modified(SENTENCE, edited) if item(edited) != item(SENTENCE) else None
    if at < len(SENTENCE) - 1:
        assert found is not ChangeClass.PUNCTUATION
        assert found is not ChangeClass.FORMATTING or (SENTENCE[at] + put).strip() in ("", "-")
    for sign in "0123456789":
        if edited.count(sign) != SENTENCE.count(sign):
            assert found not in SMALL


# --- both texts are long ---------------------------------------------------------------- #


def test_a_pair_over_the_cap_is_text_without_being_compared() -> None:
    half = "x" * (MAX_LENGTH // 2)
    assert modified(half[1:], f"{half[1:]}.") is ChangeClass.PUNCTUATION
    assert modified(half, f"{half}.") is ChangeClass.TEXT


# --- recorded EU files ------------------------------------------------------------------ #


def _recorded(name: str) -> list[ProvisionItem]:
    data = json.loads((EU_FIXTURES / f"{name}.expected.json").read_text())
    provisions = data.get("document", data)["provisions"]
    return [
        ProvisionItem.of(
            path=p["path"], ordinal=i, number=p["number"], heading=p["heading"], text=p["text"]
        )
        for i, p in enumerate(provisions)
    ]


def test_the_gdpr_as_corrected_is_all_text() -> None:
    """The regulation as published and its corrected text: "and" became "or" in Article 37, and
    "criteria" became "requirements" in others."""
    changed = {
        op.new.path: classify(op.op, op.old, op.new, correction=False)
        for op in align(_recorded("gdpr_en"), _recorded("gdpr_consolidated_en"))
        if op.op is ChangeOp.MODIFIED and op.new is not None
    }
    assert {"art_37", "art_41", "art_43", "art_70"} <= changed.keys()
    assert set(changed.values()) == {ChangeClass.TEXT}

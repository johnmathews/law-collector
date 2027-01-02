"""The contract types: DocRef, RawSnapshot and NormalizedDocument validate what W6 relies on."""

import hashlib
from datetime import UTC, date, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from lawc.collectors.base import (
    REQUIRED_FIELD_PATHS,
    Alias,
    DocRef,
    DocRefKind,
    NormalizedDocument,
    NormalizedExpression,
    NormalizedProvision,
    NormalizedWork,
    RawSnapshot,
    blank_counts,
)
from lawc.db.models import Expression, ExpressionProvision, ProvisionVersion, Work

BODY = b"<doc/>"
SHA = hashlib.sha256(BODY).hexdigest()
WHEN = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)


def expression(**overrides: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "native_id": "v1",
        "language": "nl",
        "title": "Wet",
        "valid_from": date(2026, 1, 1),
        "source_declared": True,
        "authoritative": False,
        "source_url": "https://example.test/doc.xml",
        "retrieved_at": WHEN,
        "raw_sha256": SHA,
        "source_format": "demo-xml",
        "schema_version": "demo-1",
    }
    return fields | overrides


def document(**overrides: Any) -> NormalizedDocument:
    data: dict[str, Any] = {
        "work": {"jurisdiction": "NL", "native_id": "W1", "type": "act"},
        "expression": expression(),
        "provisions": [
            {"path": "art1", "number": "1", "heading": "Begrip", "text": "Tekst een."},
            {"path": "art2", "number": "2", "heading": None, "text": "Tekst twee."},
        ],
    }
    return NormalizedDocument.model_validate(data | overrides)


# --- DocRef ------------------------------------------------------------------ #


def test_a_document_ref_needs_a_url() -> None:
    with pytest.raises(ValidationError, match="url"):
        DocRef(native_id="W1")


def test_a_withdrawal_needs_no_url_and_is_never_fetched() -> None:
    ref = DocRef(native_id="W1", kind=DocRefKind.WITHDRAWN, note="Verwijderd")
    assert ref.url is None
    assert ref.kind is DocRefKind.WITHDRAWN


def test_declared_digests_become_expected_digests() -> None:
    ref = DocRef(native_id="W1", url="https://x.test/a", sha512="AB" * 64)
    expected = ref.expected_digests()
    assert expected is not None
    assert expected.sha512 == "ab" * 64
    assert DocRef(native_id="W1", url="https://x.test/a").expected_digests() is None


def test_the_dedup_key_names_one_version_of_one_work() -> None:
    a = DocRef(native_id="W1", url="https://x.test/a", expression_native_id="v1", route="sru")
    b = DocRef(native_id="W1", url="https://x.test/a", expression_native_id="v1", route="events")
    c = DocRef(native_id="W1", url="https://x.test/a", expression_native_id="v2")
    assert a.dedup_key == b.dedup_key
    assert a.dedup_key != c.dedup_key


def test_hints_must_be_json() -> None:
    ref = DocRef(native_id="W1", url="https://x.test/a", hints={"page": 3, "tags": ["a"]})
    assert ref.model_dump(mode="json")["hints"] == {"page": 3, "tags": ["a"]}
    with pytest.raises(ValidationError):
        DocRef(native_id="W1", url="https://x.test/a", hints={"when": object()})


# --- RawSnapshot ------------------------------------------------------------- #


def test_a_raw_snapshot_checks_its_hash() -> None:
    ref = DocRef(native_id="W1", url="https://x.test/a")
    raw = RawSnapshot.from_bytes(ref, BODY, source_url="https://x.test/a", retrieved_at=WHEN)
    assert raw.sha256 == SHA
    assert raw.text() == "<doc/>"
    with pytest.raises(ValueError, match="sha256"):
        RawSnapshot(ref=ref, body=BODY, sha256="0" * 64, source_url="u", retrieved_at=WHEN)


def test_a_raw_snapshot_needs_an_aware_time() -> None:
    ref = DocRef(native_id="W1", url="https://x.test/a")
    with pytest.raises(ValueError, match="timezone"):
        RawSnapshot.from_bytes(ref, BODY, source_url="u", retrieved_at=datetime(2026, 1, 1))


# --- NormalizedDocument -------------------------------------------------------- #


def test_a_document_round_trips_through_json() -> None:
    doc = document()
    again = NormalizedDocument.model_validate_json(doc.model_dump_json())
    assert again == doc
    dumped = doc.model_dump(mode="json")
    assert dumped["expression"]["valid_from"] == "2026-01-01"
    assert dumped["provisions"][1]["heading"] is None


def test_expression_fields_match_the_expression_table() -> None:
    columns = set(Expression.__table__.columns.keys())
    # Set by the database or the pipeline, not by a parser.
    pipeline_owned = {"id", "work_id", "observed_at", "run_id", "updated_at"}
    renamed = {"source_metadata": "metadata"}
    expected = {renamed.get(name, name) for name in columns - pipeline_owned}
    # `first_seen` tells publishing how to date a version; nothing stores it.
    assert set(NormalizedExpression.model_fields) - {"first_seen"} == expected


def test_work_and_provision_fields_match_their_tables() -> None:
    work_columns = set(Work.__table__.columns.keys()) - {"id", "source_id", "created_at"}
    assert set(NormalizedWork.model_fields) == (work_columns - {"source_metadata"}) | {
        "metadata",
        "aliases",
    }
    provision_fields = {"number", "heading", "text"}
    assert provision_fields <= set(ProvisionVersion.__table__.columns.keys())
    # What equal texts can differ in stands at the link to the version, not at the text.
    of_the_link = {"kind", "extent", "source_changed_on", "state"}
    assert of_the_link <= set(ExpressionProvision.__table__.columns.keys())
    assert set(NormalizedProvision.model_fields) == provision_fields | of_the_link | {"path"}


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"language": "NL"}, "language"),
        ({"valid_to": date(2026, 1, 1)}, "valid_to"),
        ({"efficacy_from": date(2026, 3, 1), "efficacy_to": date(2026, 2, 1)}, "efficacy_to"),
        ({"raw_sha256": "xyz"}, "raw_sha256"),
        ({"retrieved_at": datetime(2026, 1, 1)}, "timezone"),
        ({"source_format": ""}, "source_format"),
    ],
)
def test_expression_rules(overrides: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        document(expression=expression(**overrides))


def test_provision_paths_are_unique_and_not_empty() -> None:
    twice = [{"path": "art1", "text": "a"}, {"path": "art1", "text": "b"}]
    with pytest.raises(ValidationError, match="art1"):
        document(provisions=twice)
    with pytest.raises(ValidationError, match="path"):
        document(provisions=[{"path": "", "text": "a"}])


def test_aliases_are_unique_and_schemes_lowercase() -> None:
    work = {
        "jurisdiction": "EU",
        "native_id": "uuid",
        "type": "act",
        "aliases": [{"scheme": "celex", "value": "C/2026/06423"}],
    }
    doc = document(work=work)
    assert doc.work.aliases == (Alias(scheme="celex", value="C/2026/06423"),)
    with pytest.raises(ValidationError, match="scheme"):
        document(work=work | {"aliases": [{"scheme": "CELEX", "value": "x"}]})
    with pytest.raises(ValidationError, match="twice"):
        document(work=work | {"aliases": [{"scheme": "eli", "value": "x"}] * 2})


AMENDMENT: dict[str, Any] = {"source_id": "eff-1", "affecting": "2027 c. 5"}


def test_a_document_says_nothing_or_none_or_some_of_the_amendments_still_to_come() -> None:
    """Absent and empty differ: the source does not say, and the source says that there is none."""
    silent, none = document(), document(unapplied_effects=[])
    assert silent.unapplied_effects is None
    assert "unapplied_effects" not in silent.model_dump(mode="json")
    assert none.model_dump(mode="json")["unapplied_effects"] == []
    dates = [{"on": "2027-04-06", "part": "for specified purposes"}, {"on": "2027-07-01"}]
    some = document(unapplied_effects=[AMENDMENT | {"dates": dates, "date_to_come": True}])
    for given in (silent, none, some):
        again = NormalizedDocument.model_validate(given.model_dump(mode="json"))
        assert again == given
    assert some.unapplied_effects is not None
    (one,) = some.unapplied_effects
    assert [(date.on.isoformat(), date.part) for date in one.dates] == [
        ("2027-04-06", "for specified purposes"),
        ("2027-07-01", None),
    ]
    assert (one.requires_applied, one.affecting_url, one.effect_type) == (None, None, None)


def test_one_id_stands_once_among_the_amendments_of_a_document() -> None:
    other = AMENDMENT | {"source_id": "eff-2"}
    assert document(unapplied_effects=[AMENDMENT, other]).unapplied_effects
    with pytest.raises(ValidationError, match="listed twice: eff-1"):
        document(unapplied_effects=[AMENDMENT, other, AMENDMENT])


@pytest.mark.parametrize(
    ("wrong", "message"),
    [
        ({"source_id": ""}, "source_id"),
        ({"affecting": ""}, "affecting"),
        ({"affecting_url": "http://laws.example.test/2027/5"}, "affecting_url"),
        ({"affecting_url": ""}, "affecting_url"),
        ({"dates": [{"on": "soon"}]}, "dates"),
        ({"dates": [{"on": "2027-04-06", "part": ""}]}, "part"),
        ({"effect_type": ""}, "effect_type"),
        ({"notes": "x"}, "notes"),
    ],
)
def test_amendment_rules(wrong: dict[str, Any], message: str) -> None:
    given = document(unapplied_effects=[AMENDMENT | {"affecting_url": "https://laws.example.test"}])
    assert given.unapplied_effects
    with pytest.raises(ValidationError, match=message):
        document(unapplied_effects=[AMENDMENT | wrong])


def test_identifiers_have_no_shape_check() -> None:
    # F23: real CELEX values vary in shape; only "not empty" is checked.
    for value in ("C/2026/06423", "52026AS122461", "32026D06441"):
        document(work={"jurisdiction": "EU", "native_id": value, "type": "act"})
    with pytest.raises(ValidationError, match="native_id"):
        document(work={"jurisdiction": "EU", "native_id": "", "type": "act"})


def test_documents_are_immutable() -> None:
    doc = document()
    with pytest.raises(ValidationError):
        doc.work.native_id = "other"


# --- required fields ------------------------------------------------------------ #


def test_required_field_paths_cover_every_field() -> None:
    assert "expression.title" in REQUIRED_FIELD_PATHS
    assert "work.native_id" in REQUIRED_FIELD_PATHS
    assert "provisions" in REQUIRED_FIELD_PATHS
    assert "provisions.text" in REQUIRED_FIELD_PATHS
    assert "provisions.colour" not in REQUIRED_FIELD_PATHS


def test_blank_counts_per_required_field() -> None:
    doc = document(
        expression=expression(title="  "),
        provisions=[
            {"path": "a", "text": "x", "heading": None},
            {"path": "b", "text": "", "heading": "H"},
        ],
    )
    assert blank_counts(doc, "expression.title") == (1, 1)
    assert blank_counts(doc, "expression.language") == (0, 1)
    assert blank_counts(doc, "provisions.text") == (1, 2)
    assert blank_counts(doc, "provisions.heading") == (1, 2)
    assert blank_counts(doc, "provisions") == (0, 1)
    assert blank_counts(document(provisions=[]), "provisions") == (1, 1)
    with pytest.raises(KeyError):
        blank_counts(doc, "provisions.colour")

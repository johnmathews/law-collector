"""The provenance every document-bearing response carries (W14 attaches it)."""

import re
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from lawc.api.provenance import Licence, Provenance
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Expression

DIGEST = "ab" * 32
API_DOC = Path(__file__).resolve().parents[2] / "docs" / "api.md"


def _expression(**fields: object) -> Expression:
    values: dict[str, object] = {
        "work_id": 1,
        "language": "nl",
        "valid_from": date(2026, 1, 1),
        "source_declared": True,
        "authoritative": False,
        "authentic_url": None,
        "source_url": "https://toy.example.test/docs/W1.json",
        "retrieved_at": datetime(2026, 12, 14, 6, 31, tzinfo=UTC),
        "raw_sha256": DIGEST,
        "source_format": "toy-json",
    }
    return Expression(**(values | fields))


def test_provenance_for_an_expression_takes_terms_from_source_toml(
    toy: RegisteredSource,
) -> None:
    provenance = Provenance.for_expression(_expression(), toy.config)
    assert provenance.model_dump(mode="json") == {
        "source": "toy_source",
        "source_url": "https://toy.example.test/docs/W1.json",
        "retrieved_at": "2026-12-14T06:31:00Z",
        "sha256": DIGEST,
        "licence": {
            "name": "CC0 1.0",
            "url": "https://creativecommons.org/publicdomain/zero/1.0/",
        },
        "attribution": "Toy data, no attribution needed.",
        "authoritative": False,
        "authentic_url": None,
        "integrity": "none",
    }


def test_an_authentic_version_is_linked(toy: RegisteredSource) -> None:
    expression = _expression(authoritative=True, authentic_url="https://eur-lex.example/oj.pdf")
    provenance = Provenance.for_expression(expression, toy.config)
    assert provenance.authoritative is True
    assert provenance.authentic_url == "https://eur-lex.example/oj.pdf"


def test_the_digest_must_be_lowercase_sha256_hex(toy: RegisteredSource) -> None:
    with pytest.raises(ValidationError):
        Provenance.for_expression(_expression(raw_sha256="AB" * 32), toy.config)


def test_licence_is_built_from_the_source_config(toy: RegisteredSource) -> None:
    assert Licence.of(toy.config) == Licence(
        name="CC0 1.0", url="https://creativecommons.org/publicdomain/zero/1.0/"
    )


def test_the_schema_documents_every_field() -> None:
    schema = Provenance.model_json_schema()
    for name, field in schema["properties"].items():
        assert field.get("description"), name
    assert "never the authentic" in schema["description"]


@pytest.mark.parametrize(
    ("metadata", "integrity"),
    [
        ({}, "none"),
        ({"einddatum": "2026-12-04"}, "none"),
        ({"integrity": {"status": "verified"}}, "verified"),
        (
            {
                "integrity": {
                    "status": "unverified",
                    "algorithm": "sha512",
                    "declared_size": 4521,
                    "served_size": 37754,
                }
            },
            "unverified",
        ),
        ({"integrity": {"status": "something else"}}, "none"),
        ({"integrity": "verified"}, "none"),
    ],
)
def test_integrity_is_read_from_the_expressions_source_metadata(
    toy: RegisteredSource, metadata: dict[str, object], integrity: str
) -> None:
    provenance = Provenance.for_expression(_expression(source_metadata=metadata), toy.config)
    assert provenance.integrity == integrity


def test_integrity_is_one_of_three_values_in_the_schema() -> None:
    field = Provenance.model_json_schema()["properties"]["integrity"]
    assert field["enum"] == ["verified", "unverified", "none"]
    assert "stale" in field["description"]


def test_the_api_doc_explains_the_three_integrity_values() -> None:
    text = API_DOC.read_text(encoding="utf-8")
    section = text[text.index("## 6. Provenance") : text.index("## 7.")]
    assert re.search(r"\| `integrity` \|", section)
    for value in ("verified", "unverified", "none"):
        assert re.search(rf"- `{value}`: ", section), value

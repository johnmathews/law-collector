"""Which version of a law a CELLAR reference is, from its metadata alone (W75): the file may
be one that we cannot read."""

from datetime import date
from typing import Any

import pytest

from lawc.collectors.base import DocRef, KnownVersion, KnowsVersions
from lawc.collectors.registry import Registry

UUID = "00000000-0000-4000-8000-000000000001"


def _ref(cls: str, metadata: dict[str, Any], native_id: str = UUID) -> DocRef:
    return DocRef(
        native_id=native_id,
        url=f"https://publications.europa.eu/resource/cellar/{UUID}",
        expression_native_id=f"{UUID}.nl",
        language="nl",
        hints={"cellar_id": UUID, "class": cls, "metadata": metadata},
    )


def _version_of(ref: DocRef) -> KnownVersion | None:
    collector = Registry.discover().get("eu_cellar").create()
    assert isinstance(collector, KnowsVersions)
    return collector.version_of(ref)


def test_a_consolidated_version_starts_on_its_consolidation_date() -> None:
    ref = _ref(
        "act_consolidated",
        {
            "celex": ["02005R0396-20260819"],
            "date_consolidated": ["2026-08-19"],
            "date_document": ["2005-02-23"],
        },
        native_id="consolidated:32005R0396",
    )
    assert _version_of(ref) == KnownVersion(date(2026, 8, 19), "02005R0396-20260819")


def test_an_act_starts_as_the_reader_would_date_it() -> None:
    ref = _ref("resource_legal", {"celex": ["32020R0001"], "date_document": ["2020-01-02"]})
    assert _version_of(ref) == KnownVersion(date(2020, 1, 2), "32020R0001")


@pytest.mark.parametrize("metadata", [{}, {"date_consolidated": ["soon"]}])
def test_without_a_date_it_says_nothing(metadata: dict[str, Any]) -> None:
    assert _version_of(_ref("act_consolidated", metadata)) is None


def test_a_reference_without_hints_says_nothing() -> None:
    assert _version_of(DocRef(native_id="X", url="https://example.test/x")) is None

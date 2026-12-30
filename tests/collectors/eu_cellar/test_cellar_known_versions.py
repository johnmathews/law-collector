"""Which version of a law a CELLAR reference is, from its metadata alone (W75): the file may
be one that we cannot read."""

from datetime import date
from typing import TYPE_CHECKING, Any

import pytest

from lawc.collectors.base import DocRef, KnownVersion, KnowsVersions
from lawc.collectors.registry import Registry

if TYPE_CHECKING:
    from tests.collectors.eu_cellar.conftest import Kit, MakeCollector

RESOURCE_LEGAL = "http://publications.europa.eu/ontology/cdm#resource_legal"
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


# --- what the EU still offers ---------------------------------------------------------------- #


async def test_it_says_which_documents_the_eu_still_offers(
    kit: "type[Kit]", online: "MakeCollector"
) -> None:
    """Only a law described with a text says that another language is gone: the EU describes
    some works without their texts for a few hours (W71), and that says nothing."""
    dutch, bare, unknown, unread = (f"{UUID[:-1]}{number}" for number in range(2, 6))
    described: dict[str, dict[str, list[str]]] = {
        dutch: {"celex": ["32020R0001"], "sector": ["3"], "format": ["NLD|fmx4"]},
        bare: {"celex": ["32020R0002"], "sector": ["3"]},
    }
    api = kit.Api()
    for work, metadata in described.items():
        for key, values in ({"type": [RESOURCE_LEGAL]} | metadata).items():
            api.rows += [
                {
                    "work": {"type": "uri", "value": f"{kit.cellar}{work}"},
                    "k": {"type": "literal", "value": key},
                    "v": {"type": "literal", "value": value},
                }
                for value in values
            ]
    async with online(api) as collector:
        await collector.described_documents([dutch, bare, unknown])
        assert collector.offers(f"{dutch}.nl") is True
        assert collector.offers(f"{dutch}.de") is False
        assert collector.offers(f"{bare}.nl") is None
        assert collector.offers(f"{unknown}.nl") is None
        assert collector.offers(f"{unread}.nl") is None

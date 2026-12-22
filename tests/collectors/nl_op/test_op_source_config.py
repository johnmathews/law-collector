"""Pins on nl_op's `source.toml`: the hosts it may contact and its health settings.

These pin values, not behaviour; docs/sources/nl-op.md §2 and §7 explain each one. A
change here is a decision: update the doc with it.
"""

import pytest

from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.registry import RegisteredSource
from lawc.fetch import Fetcher, HostNotAllowedError, ManualClock


def test_pin_only_the_two_repository_hosts_are_allowed(nl_op: RegisteredSource) -> None:
    policies = nl_op.config.host_policies()
    assert set(policies) == {
        "repository.officiele-overheidspublicaties.nl",
        "repository.overheid.nl",
    }
    assert {policy.accept for policy in policies.values()} == {"application/xml"}
    sru = policies["repository.overheid.nl"]
    assert (sru.rate_per_second, sru.max_concurrency) == (1, 1)
    assert not any(policy.accept_statuses for policy in policies.values())


@pytest.mark.parametrize(
    "url",
    [
        "https://zoek.officielebekendmakingen.nl/stb-2026-454.html",
        "https://wetten.overheid.nl/BWBR0001840",
        "https://zoekservice.overheid.nl/sru/Search",
    ],
)
async def test_the_fetch_layer_refuses_every_other_host(nl_op: RegisteredSource, url: str) -> None:
    async with Fetcher(
        nl_op.config.host_policies(), InMemoryBlobStore(), clock=ManualClock()
    ) as fetcher:
        with pytest.raises(HostNotAllowedError):
            await fetcher.fetch(url)


def test_pin_health_settings(nl_op: RegisteredSource) -> None:
    health = nl_op.config.health
    assert (health.volume_min, health.volume_max) == (0, 5000)
    assert health.change_threshold == 0.05
    assert set(health.required_fields) == {
        "work.type",
        "expression.title",
        "provisions",
        "provisions.text",
    }


def test_pin_disabled_until_backfilled_and_declared_schemas(nl_op: RegisteredSource) -> None:
    assert nl_op.config.enabled is False
    assert nl_op.config.schema_versions == (
        "op-consolidated/op-consolidated_2014-05-15",
        "OP/2020-10-12",
        # The Staatscourant formats hand run 3 met (2026-12-17, W31; nl-op.md §5).
        "oproepingen_schema_hoofdstroom/2014-04-22",
        "oproepingen_schema_hoofdstroom/2014-04-28",
        "op-xsd/2012-2",
        "op-xsd/2012-3",
        "stop-uitlevering/1.2.0/Kennisgeving-1.3.0",
        "stop-uitlevering/1.2.0/BesluitKlassiek",
        # The text model of the file that quarantined the backfill probe of 2026-12-17 (W39).
        "stop-uitlevering/1.2.0/BesluitCompact",
        # A file that declares no schema, recognised as a court's insolvency list.
        "op-undeclared/stcrt-insolventies",
    )

"""Pins on nl_op's `source.toml`: the hosts it may contact, its schedule and health settings.

These pin values, not behaviour; docs/sources/nl-op.md §2, §4.1 and §7 explain each one. A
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


def test_pin_daily_schedule_and_first_run_lookback(nl_op: RegisteredSource) -> None:
    schedule = nl_op.config.schedule
    assert (schedule.cron, schedule.timezone) == ("45 6 * * *", "Europe/Amsterdam")
    assert schedule.overlap_hours == 48
    assert schedule.initial_lookback_days == 2


def test_pin_enabled_after_the_backfill_and_declared_schemas(nl_op: RegisteredSource) -> None:
    # Switched on by W44 (nl-op.md section 4.1), after the backfill and the catch-up run.
    assert nl_op.config.enabled is True
    assert nl_op.config.schema_versions == (
        # XSD files. The Staatscourant formats hand run 3 met (2026-12-17, W31; nl-op.md §5),
        # and backfill run 20's budget papers and SDU transitie URL (W40).
        "op-consolidated/op-consolidated_2014-05-15",
        "OP/2020-10-12",
        "OP/2012-04-13",
        "oproepingen_schema_hoofdstroom/2014-04-22",
        "oproepingen_schema_hoofdstroom/2014-04-28",
        "op-xsd/2012-1",
        "op-xsd/2012-2",
        "op-xsd/2012-3",
        "op-xsd-transitie/2014-05-15",
        # STOP text models: run 3, the probe of 2026-12-17 (BesluitCompact, W39) and run 20
        # (the unversioned Kennisgeving and BesluitCompact-1.3.0, W40).
        "stop-uitlevering/1.2.0/Kennisgeving-1.3.0",
        "stop-uitlevering/1.2.0/Kennisgeving",
        "stop-uitlevering/1.2.0/BesluitKlassiek",
        "stop-uitlevering/1.2.0/BesluitCompact",
        "stop-uitlevering/1.2.0/BesluitCompact-1.3.0",
        # The pre-2009 SDU markup of runs 21 and 25 (W43).
        "op-sdu/stcart/1.5",
        "op-sdu/staatsbl/axml_1.8",
        # The one DTD-declared file shape nl_op accepts (W40), a file that declares no
        # schema, recognised as a court's insolvency list, and any other officiele-publicatie
        # that declares none (run 22, W43).
        "op-dtd/offpublicatie-1.0",
        "op-undeclared/stcrt-insolventies",
        "op-undeclared/officiele-publicatie",
    )
    # Named and refused on purpose: a parse failure, not drift (run 25, W43).
    assert nl_op.config.refused_schema_versions == ("op-refused/tangelo-document",)

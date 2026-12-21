"""`lawc count` (W32): how big a scoped backfill is before it runs.

    lawc count eu_cellar [--route R ...] [--from D --to D]

One COUNT per route of the collector's own part patterns, and with more than one route a
COUNT of their UNION: works, estimated documents and days per route, then the sum, the
overlap and the distinct total. The answers are the endpoint's, recorded on 2026-12-17
(`recorded/sparql-count-2026-12-17-*`, conftest); the command reaches them through the
fetch layer and `cli.discovery_transport`.
"""

from datetime import date
from typing import TYPE_CHECKING

import httpx2
import pytest

from lawc import cli
from lawc.collectors.base import CountsWorks
from lawc.collectors.eu_cellar.collector import SCOPED_ROUTES, EuCellarCollector
from lawc.collectors.eu_cellar.sparql import SCOPE, scope_count_query
from lawc.collectors.registry import RegisteredSource
from lawc.fetch import ManualClock

if TYPE_CHECKING:
    from tests.collectors.eu_cellar.conftest import CellarApi, Kit

FROM, TO = date(2024, 12, 17), date(2026, 12, 17)
RECORDED = "sparql-count-2026-12-17-"
COUNT = "SELECT (COUNT(DISTINCT ?work) AS ?works)"
WINDOW = ["--from", "2024-12-17", "--to", "2026-12-17"]


def counted_api(kit: "type[Kit]") -> "CellarApi":
    """CELLAR answering the four recorded COUNTs."""
    api = kit.Api()
    for part in SCOPE:
        query = scope_count_query([part], FROM, TO)
        api.counts[query] = kit.recorded(f"{RECORDED}{part.name}.json")
    api.counts[scope_count_query(SCOPE, FROM, TO)] = kit.recorded(f"{RECORDED}all.json")
    return api


@pytest.fixture
def cellar(monkeypatch: pytest.MonkeyPatch, kit: "type[Kit]") -> "CellarApi":
    api = counted_api(kit)
    transport: httpx2.AsyncBaseTransport = api.transport()
    monkeypatch.setattr(cli, "discovery_transport", lambda: transport)
    monkeypatch.setattr(cli, "discovery_clock", ManualClock)  # pacing and backoff never wait
    return api


def test_the_recordings_answer_the_queries_the_command_sends(kit: "type[Kit]") -> None:
    for part in SCOPE:
        recorded = kit.recorded(f"{RECORDED}{part.name}.rq").decode().strip()
        assert recorded == scope_count_query([part], FROM, TO)
    assert kit.recorded(f"{RECORDED}all.rq").decode().strip() == scope_count_query(SCOPE, FROM, TO)


def test_eu_cellar_counts_its_scoped_routes(eu_cellar: RegisteredSource) -> None:
    collector = eu_cellar.create()
    assert isinstance(collector, EuCellarCollector)
    assert isinstance(collector, CountsWorks)
    assert list(collector.countable_routes()) == list(SCOPED_ROUTES)
    assert (collector.documents_per_work, collector.seconds_per_document) == (3.9, 4.1)


async def test_count_of_every_scoped_route_gives_the_overlap_and_the_distinct_total(
    cellar: "CellarApi", capsys: pytest.CaptureFixture[str]
) -> None:
    assert await cli.main_async(["count", "eu_cellar", *WINDOW]) == 0
    out = capsys.readouterr().out
    lines = [" ".join(line.split()) for line in out.splitlines()]
    # works, documents at 3.9 a work, days at 4.1 s a document
    assert "sparql-consolidated-in-force 15,220 59,358 2.8" in lines
    assert "sparql-acts-in-force 40,456 157,778 7.5" in lines
    assert "sparql-oj-by-date 20,072 78,281 3.7" in lines
    assert "sum 75,748 295,417 14.0" in lines
    assert "overlap 3,956 15,428 0.7" in lines
    assert "distinct 71,792 279,989 13.3" in lines
    assert "3.9 documents a work, 4.1 s a document" in out
    assert cellar.queries(COUNT) == [
        *(scope_count_query([part], FROM, TO) for part in SCOPE),
        scope_count_query(SCOPE, FROM, TO),
    ]


async def test_count_of_one_route_asks_one_count(
    cellar: "CellarApi", capsys: pytest.CaptureFixture[str]
) -> None:
    args = ["count", "eu_cellar", "--route", "sparql-acts-in-force", *WINDOW]
    assert await cli.main_async(args) == 0
    lines = [" ".join(line.split()) for line in capsys.readouterr().out.splitlines()]
    assert "sparql-acts-in-force 40,456 157,778 7.5" in lines
    assert not [line for line in lines if line.startswith(("sum", "overlap", "distinct"))]
    assert len(cellar.queries(COUNT)) == 1


@pytest.mark.parametrize(
    ("args", "said"),
    [
        (["count", "eu_cellar", "--route", "feed"], "route feed of eu_cellar cannot count"),
        (["count", "eu_cellar", "--route", "nope"], "route nope of eu_cellar cannot count"),
        (["count", "nope"], "no source has that key"),
        (["count", "eu_cellar", "--from", "2026-12-17", "--to", "2026-12-01"], "is after"),
    ],
)
async def test_count_refuses_what_it_cannot_count(
    args: list[str], said: str, cellar: "CellarApi", capsys: pytest.CaptureFixture[str]
) -> None:
    assert await cli.main_async(args) == 2
    assert said in capsys.readouterr().err
    assert cellar.requests == []


async def test_a_source_that_cannot_count_is_a_usage_error(
    cellar: "CellarApi", capsys: pytest.CaptureFixture[str]
) -> None:
    assert await cli.main_async(["count", "nl_bwb"]) == 2
    assert "nl_bwb cannot count its works" in capsys.readouterr().err


async def test_a_partial_count_answer_is_a_failure(
    cellar: "CellarApi", capsys: pytest.CaptureFixture[str]
) -> None:
    cellar.sparql_headers = {"X-SQL-State": "S1TAT", "X-SQL-Message": "interrupted"}
    args = ["count", "eu_cellar", "--route", "sparql-acts-in-force", *WINDOW]
    assert await cli.main_async(args) == 1
    assert "X-SQL-State S1TAT" in capsys.readouterr().err
    assert len(cellar.queries(COUNT)) == 3  # asked again, twice, before it gives up

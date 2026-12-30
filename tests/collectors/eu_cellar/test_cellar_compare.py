"""`lawc compare eu_cellar --route R` (W64): the EU's list of a route against what is published.

A document is one work in one language. The command reports each listed document that is not
published, each published one that is no longer listed, with the reason found, and each listed
work that gives no document. The refutation it must survive is a document in the list that is
neither published nor reported: `everything_listed_is_accounted_for` checks it in the main tests.

CELLAR is the scripted `CellarApi`, so no test sends a request to the EU. The published
documents are rows written straight into a private Postgres database.
"""

from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from lawc import cli
from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.base import ComparesWorks
from lawc.collectors.eu_cellar import collector as collector_module
from lawc.collectors.eu_cellar import sparql as sparql_module
from lawc.collectors.eu_cellar.collector import METADATA_BATCH, EuCellarCollector
from lawc.collectors.eu_cellar.sparql import (
    ACTS_IN_FORCE,
    CONSOLIDATED_IN_FORCE,
    ScopePart,
    standing_query,
)
from lawc.collectors.registry import RegisteredSource
from lawc.config import get_settings
from lawc.db.models import (
    ChangeEvent,
    Expression,
    RawSnapshot,
    Run,
    RunKind,
    RunStatus,
    RunVerdict,
    Source,
    Tombstone,
    TombstoneReason,
    Work,
)
from lawc.db.models.fetch import FetchHost
from lawc.db.models.missing import MissingReason, MissingVersion
from lawc.db.models.staging import StagedItem
from lawc.db.session import create_session_factory
from lawc.fetch import ManualClock
from lawc.runs.locking import SourceLock, source_lock
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.collectors.eu_cellar.conftest import CellarApi, Kit, MakeCollector

CONSOLIDATED = "sparql-consolidated-in-force"
ACTS = "sparql-acts-in-force"
CDM = "http://publications.europa.eu/ontology/cdm#"
CODES = {"nl": "NLD", "en": "ENG", "de": "DEU", "fr": "FRA"}
DAY = date(2026, 12, 17)
NOW = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)


def uuid(number: int) -> str:
    return f"00000000-0000-4000-8000-{number:012x}"


def consolidation(celex: str, languages: str = "nl en de fr", **extra: list[str]) -> dict[str, Any]:
    """The metadata of one consolidated version of the act `celex` starts with."""
    return {
        "type": [f"{CDM}act_consolidated"],
        "celex": [celex],
        "based_on_celex": [f"3{celex[1:].partition('-')[0]}"],
        "format": [f"{CODES[language]}|fmx4" for language in languages.split()],
        "base_in_force": ["1"],
        **extra,
    }


def act(celex: str, languages: str = "nl en de fr", **extra: list[str]) -> dict[str, Any]:
    """The metadata of one act in force."""
    return {
        "type": [f"{CDM}resource_legal"],
        "sector": ["3"],
        "celex": [celex],
        "format": [f"{CODES[language]}|fmx4" for language in languages.split()],
        "in_force": ["1"],
        "date_document": ["2020-01-01"],
        **extra,
    }


@dataclass
class Portal:
    """CELLAR with a list of works for one part, and requests that can be made to fail."""

    api: "CellarApi"
    kit: "type[Kit]"
    part: ScopePart = CONSOLIDATED_IN_FORCE
    fail: Callable[[str], int | None] = lambda query: None
    """The status a query gets in place of its answer, or None."""
    answer: Callable[[str], bytes | None] = lambda query: None
    """The body a query gets in place of CELLAR's, or None."""
    queries: list[str] = field(default_factory=list)

    def works(self, works: dict[str, dict[str, Any]], *, listed: Sequence[str]) -> None:
        """What CELLAR knows of each work, and which of them the part lists."""
        for work, metadata in works.items():
            for key, values in metadata.items():
                for value in values:
                    self.api.rows.append(
                        {
                            "work": {"type": "uri", "value": f"{self.kit.cellar}{work}"},
                            "k": {"type": "literal", "value": key},
                            "v": {"type": "literal", "value": value},
                        }
                    )
        ordered, size = sorted(listed), sparql_module.PAGE_SIZE
        for start in range(0, len(ordered) + 1, size):
            after = f"{self.kit.cellar}{ordered[start - 1]}" if start else self.kit.first
            page = self.kit.sweep_rows(ordered[start : start + size])
            self.api.scoped[self.part.where(DAY, DAY), after] = page

    def counts(self, *answers: int) -> None:
        """The answers of the next COUNTs, one each, in place of the list's own size."""
        self.count_answers = list(answers)

    count_answers: list[int] = field(default_factory=list)

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        query = parse_qs(urlsplit(str(request.url)).query)["query"][0]
        self.queries.append(query)
        if status := self.fail(query):
            return httpx2.Response(status, text="no")
        if body := self.answer(query):
            return httpx2.Response(200, content=body)
        if is_count(query) and self.count_answers:
            return httpx2.Response(200, content=self.kit.count_answer(self.count_answers.pop(0)))
        return self.api.handle(request)


def is_count(query: str) -> bool:
    return "COUNT(DISTINCT ?work)" in query


def is_page(query: str) -> bool:
    return "SELECT DISTINCT ?work ?modified" in query


def is_standing(query: str) -> bool:
    return '"base_in_force"' in query


def is_metadata(query: str) -> bool:
    return "?work ?k ?v WHERE" in query and not is_standing(query)


@pytest.fixture
def portal(kit: "type[Kit]") -> Portal:
    return Portal(kit.Api(), kit)


@pytest.fixture
def database(fresh_database_url: str) -> Iterator[str]:
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("LAWC_DATABASE_URL", fresh_database_url)
        get_settings.cache_clear()
        yield fresh_database_url
    get_settings.cache_clear()


@pytest.fixture
async def env(
    database: str, portal: Portal, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[RunEnvironment]:
    engine = create_async_engine(database, poolclass=NullPool)
    env = RunEnvironment(
        engine=engine,
        session_factory=create_session_factory(engine),
        blobstore=InMemoryBlobStore(),
        transport=httpx2.MockTransport(portal.handle),
        clock=ManualClock(),
    )
    monkeypatch.setattr(cli, "open_environment", lambda settings: env)
    try:
        yield env
    finally:
        await engine.dispose()


@dataclass
class Published:
    """Writes published documents and past failures as a run leaves them."""

    env: RunEnvironment
    source_id: int = 0
    run_id: int = 0

    async def start(self) -> None:
        async with self.env.session_factory.begin() as session:
            source = Source(key="eu_cellar", name="CELLAR", jurisdiction="EU")
            session.add(source)
            await session.flush()
            self.source_id = source.id
            session.add(RawSnapshot(sha256="a" * 64, blob_key="a", size_bytes=1))
        self.run_id = await self.run({"route": CONSOLIDATED})

    async def run(self, stats: dict[str, Any]) -> int:
        async with self.env.session_factory.begin() as session:
            run = Run(
                source_id=self.source_id,
                kind=RunKind.BACKFILL,
                status=RunStatus.SUCCEEDED,
                verdict=RunVerdict.PUBLISHABLE,
                finished_at=NOW,
                stats=stats,
            )
            session.add(run)
            await session.flush()
            return run.id

    async def work(
        self,
        work: str,
        metadata: dict[str, Any],
        languages: str = "nl en de fr",
        run_id: int | None = None,
    ) -> None:
        """The documents of one CELLAR work, stored as the parser stores them."""
        celex = next(iter(metadata["celex"]), None)
        cls = metadata["type"][0].removeprefix(CDM)
        series = cls == "act_consolidated"
        native_id = f"consolidated:{metadata['based_on_celex'][0]}" if series else work
        shared = {"class": cls} if series else {"class": cls, "celex": celex}
        if sector := metadata.get("sector"):
            shared["sector"] = sector[0]
        async with self.env.session_factory.begin() as session:
            found = await session.scalar(select(Work).where(Work.native_id == native_id))
            row = found or Work(
                source_id=self.source_id,
                jurisdiction="EU",
                native_id=native_id,
                type=cls,
                source_metadata=shared,
            )
            session.add(row)
            await session.flush()
            for language in languages.split():
                session.add(
                    Expression(
                        work_id=row.id,
                        native_id=f"{work}.{language}",
                        language=language,
                        valid_from=DAY,
                        source_declared=True,
                        authoritative=not series,
                        source_url=f"https://example.test/{work}",
                        retrieved_at=NOW,
                        raw_sha256="a" * 64,
                        source_format="fmx4",
                        run_id=run_id or self.run_id,
                        source_metadata={"cellar": work, "celex": celex} if series else {},
                    )
                )


@pytest.fixture
async def published(env: RunEnvironment) -> Published:
    published = Published(env)
    await published.start()
    return published


@dataclass
class Report:
    code: int
    out: str
    err: str

    def lines(self, state: str) -> list[list[str]]:
        """The tab-separated lines of one state, without the state."""
        rows = [line.split("\t") for line in self.out.splitlines()]
        return [row[1:] for row in rows if row[0] == state]

    def documents(self, state: str) -> set[str]:
        return {f"{row[0]}.{row[1]}" for row in self.lines(state)}


Compare = Callable[..., Any]


@pytest.fixture
def compare(env: RunEnvironment, capsys: pytest.CaptureFixture[str]) -> Compare:
    async def run(route: str = CONSOLIDATED, options: Sequence[str] = ()) -> Report:
        capsys.readouterr()
        code = await cli.main_async(["compare", "eu_cellar", "--route", route, *options])
        captured = capsys.readouterr()
        return Report(code, captured.out, captured.err)

    return run


async def everything_listed_is_accounted_for(
    env: RunEnvironment, portal: Portal, report: Report, listed: Sequence[str]
) -> None:
    """Every (work, language) of the list is published or reported, never neither."""
    async with env.session_factory() as session:
        published = set((await session.scalars(select(Expression.native_id))).all())
    reported = report.documents("missing") | report.documents("refused")
    without = {row[0] for row in report.lines("no document")}
    unread = {row[0] for row in report.lines("not read")}
    formats = [(r["work"]["value"], r["v"]["value"]) for r in portal.api.rows if is_format(r)]
    for work in listed:
        codes = {v.partition("|")[0] for uri, v in formats if uri.endswith(work)}
        documents = {f"{work}.{language}" for language, code in CODES.items() if code in codes}
        if work in unread:
            continue
        assert documents or work in without, f"{work} is in the list and not reported"
        assert documents <= published | reported, f"{work}: a language is not reported"


def is_format(row: dict[str, Any]) -> bool:
    return bool(row["k"]["value"] == "format")


# --- what is new --------------------------------------------------------------------- #


async def test_a_missing_language_of_a_published_work_is_reported(
    env: RunEnvironment, portal: Portal, published: Published, compare: Compare
) -> None:
    whole, partly = uuid(1), uuid(2)
    works = {
        whole: consolidation("02016R0679-20160504"),
        partly: consolidation("01995R1683-20200101"),
    }
    portal.works(works, listed=[whole, partly])
    await published.work(whole, works[whole])
    await published.work(partly, works[partly], "en de fr")

    report = await compare()

    assert report.code == cli.EXIT_OK, report.err
    assert report.lines("missing") == [[partly, "nl", "01995R1683-20200101", ""]]
    assert report.lines("gone") == report.lines("refused") == report.lines("no document") == []
    await everything_listed_is_accounted_for(env, portal, report, [whole, partly])


async def test_missing_refused_and_without_text_are_told_apart(
    env: RunEnvironment, portal: Portal, published: Published, compare: Compare
) -> None:
    new, silent, unreadable, too_large, failed, invalid = (uuid(n) for n in range(1, 7))
    works = {
        new: consolidation("02024R0001-20260101", "nl en"),
        silent: consolidation("02015R0830-20150529", ""),
        unreadable: consolidation("02011R1169-20250401", "de"),
        too_large: consolidation("02024R1679-20260101", "fr"),
        failed: consolidation("02014R0361-20200101", "de"),
        invalid: consolidation("02014R0362-20200101", "nl"),
    }
    portal.works(works, listed=list(works))
    run = await published.run(
        {
            "failed_snapshots": [[f"{unreadable}.de", "b" * 64]],
            "failed_documents": [
                {
                    "expression_native_id": f"{invalid}.nl",
                    "stage": "invalid_document",
                    "reason": "two provisions\nof one name",
                },
                {
                    "expression_native_id": f"{too_large}.fr",
                    "stage": "fetch",
                    "reason": "fetch error for x: response body exceeds the 536870912 bytes limit",
                },
                {
                    "expression_native_id": f"{failed}.de",
                    "stage": "fetch",
                    "reason": "fetch error for x: HTTP 500",
                },
            ],
        }
    )

    report = await compare()

    assert report.code == cli.EXIT_OK, report.err
    assert report.documents("missing") == {f"{new}.nl", f"{new}.en", f"{failed}.de"}
    [note] = [row[3] for row in report.lines("missing") if row[0] == failed]
    assert note == f"run {run}, fetch: fetch error for x: HTTP 500"
    assert report.documents("refused") == {f"{unreadable}.de", f"{too_large}.fr", f"{invalid}.nl"}
    notes = {row[0]: row[3] for row in report.lines("refused")}
    assert notes[unreadable] == f"run {run}, parse"
    assert "536870912 bytes limit" in notes[too_large]
    assert notes[invalid] == f"run {run}, invalid_document: two provisions of one name"
    assert report.lines("no document") == [[silent, "", "02015R0830-20150529", "no_text_language"]]
    await everything_listed_is_accounted_for(env, portal, report, list(works))


async def test_an_act_that_the_eu_has_not_dated_gives_no_document(
    env: RunEnvironment, portal: Portal, published: Published, compare: Compare
) -> None:
    """It is not missing, so nobody is told to collect it, and it is no error."""
    undated = uuid(1)
    portal.part = ACTS_IN_FORCE
    portal.works({undated: act("32026R2673", date_document=[])}, listed=[undated])
    await published.run({})
    report = await compare(ACTS)
    assert report.code == cli.EXIT_OK, report.err
    assert report.lines("no document") == [[undated, "", "32026R2673", "no_start_date"]]
    assert report.lines("missing") == report.lines("gone") == []


async def test_what_a_run_found_too_large_or_refused_in_its_look_back_is_refused(
    portal: Portal, published: Published, compare: Compare
) -> None:
    """W71: a run lists every document it could not collect, and so does its look-back."""
    large, unread, failed = (uuid(number) for number in range(1, 4))
    works = {work: consolidation("02024R1679-20260101", "nl") for work in (large, unread, failed)}
    portal.works(works, listed=list(works))
    download = {"expression_native_id": f"{failed}.nl", "stage": "fetch", "reason": "HTTP 500"}
    late = {
        "failed_expressions": [[f"{unread}.nl", "parse", "d1"], [f"{failed}.nl", "fetch", "d2"]],
        "failed_documents": [download],
    }
    normal = [[f"{large}.nl", "too_large", "d3"]]
    run = await published.run({"failed_expressions": normal, "look_back": late})
    report = await compare()
    notes = {row[0]: row[3] for row in (*report.lines("refused"), *report.lines("missing"))}
    assert report.documents("refused") == {f"{large}.nl", f"{unread}.nl"}
    assert notes == {
        large: f"run {run}, fetch: over the download limit",
        unread: f"run {run}, parse",
        failed: f"run {run}, fetch: HTTP 500",
    }


async def test_the_last_failure_of_a_document_is_the_one_named(
    portal: Portal, published: Published, compare: Compare
) -> None:
    """A document refused once and only failing to download since is missing, not refused."""
    works = {uuid(1): consolidation("02024R0001-20260101", "nl")}
    portal.works(works, listed=[uuid(1)])
    named = {"expression_native_id": f"{uuid(1)}.nl", "stage": "fetch", "reason": "HTTP 500"}
    await published.run({"failed_snapshots": [[f"{uuid(1)}.nl", "b" * 64]]})
    last = await published.run({"failed_documents": [named]})
    report = await compare()
    assert report.lines("refused") == []
    [row] = report.lines("missing")
    assert row[3] == f"run {last}, fetch: HTTP 500"


async def test_the_new_works_come_in_lists_that_the_works_option_takes(
    portal: Portal,
    published: Published,
    compare: Compare,
    eu_cellar: RegisteredSource,
) -> None:
    works = {uuid(n): consolidation(f"02024R{n:04}-20260101", "nl en") for n in range(1, 104)}
    portal.works(works, listed=list(works))

    report = await compare()

    commands = [
        line.split() for line in report.out.splitlines() if line.startswith("lawc backfill")
    ]
    assert [len(command[6:]) for command in commands] == [100, 3]
    parser = cli._parser()
    collector = eu_cellar.create()
    assert isinstance(collector, EuCellarCollector)
    named: list[str] = []
    for command in commands:
        args = parser.parse_args(command[1:])
        assert (args.command, args.source) == ("backfill", "eu_cellar")
        collector.check_works(args.works, args.route)  # raises for a list it cannot take
        named += args.works
    assert named == sorted(works)  # each work once, though it misses two languages


# --- what is gone -------------------------------------------------------------------- #


async def test_a_gone_version_has_its_reason_or_is_unexplained(
    env: RunEnvironment, portal: Portal, published: Published, compare: Compare
) -> None:
    stays, fresh, replaced, unknown, repealed, unmarked, textless, puzzling = (
        uuid(n) for n in range(1, 9)
    )
    same = "02005L0029-20260927"
    known = {
        stays: consolidation("02016R0679-20160504", "nl en"),
        fresh: consolidation(same, "nl"),
        repealed: consolidation("01995L0046-20031120", "nl", base_in_force=["0"]),
        unmarked: consolidation("01996L0001-20031120", "nl", base_in_force=[]),
        textless: consolidation("02017A1207-20260609", ""),
        puzzling: consolidation("02024R1028-20240429", "nl", base_in_force=["true"]),
    }
    portal.works(known, listed=[stays, fresh])
    await published.work(stays, known[stays], "nl en de")
    await published.work(fresh, known[fresh], "nl")
    await published.work(replaced, consolidation(same), "nl")
    await published.work(unknown, consolidation("02026R1738-20260724"), "de")
    for work in (repealed, unmarked, textless, puzzling):
        await published.work(work, known[work], "nl")
    await published.work(uuid(20), act("32019R0023"), "nl")  # an act: not of this route's kind

    report = await compare()

    assert report.code == cli.EXIT_OK, report.err
    reasons = {(row[0], row[1]): row[3] for row in report.lines("gone")}
    assert reasons == {
        (stays, "de"): "the EU does not offer this language",
        (replaced, "nl"): f"the list has the same version under another id: {fresh}",
        (unknown, "de"): "the EU does not know this work (no_metadata)",
        (repealed, "nl"): "its base act is not in force",
        (unmarked, "nl"): "its base act has no in-force mark",
        (textless, "nl"): "it gives no document (no_text_language)",
        (puzzling, "nl"): "unexplained",
    }
    assert "gone from the list: 7 (1 unexplained)" in report.out
    assert "nothing is withdrawn" in report.out
    async with env.session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Tombstone)) == 0


async def test_a_listed_work_that_lost_all_its_texts_says_so_for_each_document(
    portal: Portal, published: Published, compare: Compare
) -> None:
    now = consolidation("02016R0679-20160504", "")
    portal.works({uuid(1): now}, listed=[uuid(1)])
    await published.work(uuid(1), consolidation("02016R0679-20160504"), "nl")
    report = await compare()
    assert [row[3] for row in report.lines("gone")] == [
        "its work is listed and gives no document (no_text_language)"
    ]


async def test_the_acts_in_force_are_compared_with_the_acts_alone(
    env: RunEnvironment, portal: Portal, published: Published, compare: Compare
) -> None:
    stays, covered, repealed, moved, puzzling, notice, version = (uuid(n) for n in range(1, 8))
    unmarked, replaced, nameless, nameless_too = (uuid(n) for n in range(8, 12))
    works = {
        stays: act("32019R0023", "nl en"),
        covered: act("32019R0024", "nl", consolidated_as=["02019R0024-20250101", "02019R0024-2"]),
        repealed: act("32019R0035", "nl", in_force=["false"]),
        moved: act("32019R0036", "nl", sector=["5"]),
        puzzling: act("32019R0037", "nl"),
        nameless: {**act("", "nl"), "celex": []},
        nameless_too: {**act("", "nl"), "celex": []},
    }
    portal.part = ACTS_IN_FORCE
    portal.works(works, listed=[stays, nameless])
    published.run_id = await published.run({"route": ACTS})
    await published.work(stays, works[stays], "nl")
    for work in (covered, repealed, moved, puzzling):
        await published.work(work, act(works[work]["celex"][0]), "nl")
    await published.work(unmarked, {**act("32019R0040"), "sector": []}, "nl")
    await published.work(replaced, act("32019R0023"), "nl")
    await published.work(nameless, works[nameless], "nl")
    await published.work(nameless_too, works[nameless_too], "nl")
    # Neither is an act of sector 3, so this route never lists them: not gone.
    oj = {"type": [f"{CDM}official-journal-act"], "celex": ["C/2026/6591"], "sector": ["C"]}
    await published.work(notice, oj, "nl")
    await published.work(version, consolidation("02016R0679-20160504"), "nl")

    report = await compare(ACTS)

    assert report.code == cli.EXIT_OK, report.err
    assert report.documents("missing") == {f"{stays}.en"}
    assert {row[0]: row[3] for row in report.lines("gone")} == {
        covered: "a consolidated version covers it: 02019R0024-20250101",
        repealed: "it is not in force",
        moved: "it is not legislation (sector 3)",
        puzzling: "unexplained",
        unmarked: "the EU does not know this work (no_metadata)",
        replaced: f"the list has the same version under another id: {stays}",
        nameless_too: "unexplained",
    }


async def test_a_document_of_another_route_is_not_called_gone(
    portal: Portal, published: Published, compare: Compare
) -> None:
    """The feed and the OJ route publish works that the in-force list may never have held."""
    repealed = consolidation("01995L0046-20031120", "nl", base_in_force=["0"])
    listed = consolidation("02016R0679-20160504", "nl")
    portal.works({uuid(1): repealed, uuid(2): listed}, listed=[uuid(2)])
    feed = await published.run({"route": "feed"})
    await published.work(uuid(1), repealed, "nl", run_id=feed)
    await published.work(uuid(2), listed, "nl", run_id=feed)
    report = await compare()
    assert report.lines("gone") == report.lines("missing") == []
    assert report.lines("not listed") == [
        [uuid(1), "nl", "01995L0046-20031120", "its base act is not in force"]
    ]
    assert (
        "last collected through another route and not in the list: 1 (0 unexplained)" in report.out
    )


async def test_a_tombstoned_document_is_not_published(
    env: RunEnvironment, portal: Portal, published: Published, compare: Compare
) -> None:
    works = {uuid(1): consolidation("02016R0679-20160504", "nl")}
    portal.works(works, listed=[uuid(1)])
    await published.work(uuid(1), works[uuid(1)], "nl")
    async with env.session_factory.begin() as session:
        expression = await session.scalar(select(Expression.id))
        session.add(
            Tombstone(
                expression_id=expression, reason=TombstoneReason.TAKEDOWN, run_id=published.run_id
            )
        )
    report = await compare()
    assert report.documents("missing") == {f"{uuid(1)}.nl"}


# --- an incomplete result -------------------------------------------------------------- #


@pytest.fixture
def two_pages(portal: Portal, monkeypatch: pytest.MonkeyPatch) -> dict[str, dict[str, Any]]:
    """Three listed works on two pages, two works a metadata batch."""
    for module in (sparql_module, collector_module):
        monkeypatch.setattr(module, "PAGE_SIZE", 2)
    monkeypatch.setattr(collector_module, "METADATA_BATCH", 2)
    works = {uuid(n): consolidation(f"02024R{n:04}-20260101", "nl") for n in range(1, 4)}
    portal.works(works, listed=list(works))
    return works


@pytest.mark.parametrize(("status", "tries"), [(500, 3), (403, 1)])
async def test_a_page_that_fails_makes_the_result_incomplete_and_nothing_gone(
    status: int,
    tries: int,
    portal: Portal,
    published: Published,
    compare: Compare,
    two_pages: dict[str, dict[str, Any]],
) -> None:
    await published.work(uuid(3), two_pages[uuid(3)], "nl")  # listed on the page that fails
    portal.fail = lambda query: (
        status if is_page(query) and "FILTER(STR(?work) >" in query else None
    )
    report = await compare()
    assert report.code == cli.EXIT_FAILED
    assert "INCOMPLETE" in report.out.splitlines()[0]
    assert report.lines("gone") == []
    assert "gone from the list: not compared" in report.out
    assert [row[0] for row in report.lines("not read")] == [uuid(1), uuid(2)]
    # The failed page is the last thing the EU is asked, and a bot check is not retried.
    assert [is_page(query) for query in portal.queries[-tries:]] == [True] * tries
    assert len(portal.queries) == 2 + tries  # one count, the first page


@pytest.mark.parametrize(("status", "tries", "said"), [(403, 1, "blocked"), (500, 3, "HTTP 500")])
async def test_a_failed_request_ends_the_asking_and_names_what_was_not_read(
    status: int,
    tries: int,
    said: str,
    env: RunEnvironment,
    portal: Portal,
    published: Published,
    compare: Compare,
    two_pages: dict[str, dict[str, Any]],
) -> None:
    """A bot check (403) is met once and never retried; a failure is retried by the fetch layer."""
    portal.fail = lambda query: status if is_metadata(query) and uuid(3) in query else None
    await published.work(uuid(3), two_pages[uuid(3)], "nl")  # listed, not read: not gone
    await published.work(uuid(9), consolidation("02026R1738-20260724"), "de")
    report = await compare()
    assert report.code == cli.EXIT_FAILED
    assert "INCOMPLETE" in report.out.splitlines()[0]
    assert said in report.out
    assert report.documents("missing") == {f"{uuid(1)}.nl", f"{uuid(2)}.nl"}
    assert [row[0] for row in report.lines("not read")] == [uuid(3)]
    # The list itself is whole, so the document is gone; nobody was asked why.
    assert [(row[0], row[3]) for row in report.lines("gone")] == [(uuid(9), "reason not asked")]
    asked = [is_metadata(query) and uuid(3) in query for query in portal.queries]
    assert asked == [False] * (len(asked) - tries) + [True] * tries  # nothing after it
    await everything_listed_is_accounted_for(env, portal, report, list(two_pages))


async def test_a_reason_that_cannot_be_asked_is_not_called_unexplained(
    portal: Portal, published: Published, compare: Compare
) -> None:
    gone = consolidation("02026R1738-20260724")
    portal.works({uuid(1): gone}, listed=[])
    await published.work(uuid(1), gone, "de")
    portal.fail = lambda query: 500 if is_standing(query) else None
    report = await compare()
    assert report.code == cli.EXIT_FAILED
    assert [row[3] for row in report.lines("gone")] == ["reason not asked"]
    assert "INCOMPLETE" in report.out.splitlines()[0]


async def test_reasons_that_may_have_been_cut_short_are_not_used(
    portal: Portal,
    published: Published,
    compare: Compare,
    kit: "type[Kit]",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An answer of as many rows as the query allows may miss the mark that matters."""
    gone = consolidation("02026R1738-20260724")
    portal.works({uuid(1): gone}, listed=[])
    await published.work(uuid(1), gone, "de")
    monkeypatch.setattr(collector_module, "METADATA_ROW_CAP", 50)
    portal.answer = lambda query: (
        kit.sparql_answer(portal.api.rows[:1] * 50) if is_standing(query) else None
    )
    report = await compare()
    assert report.code == cli.EXIT_FAILED
    assert [row[3] for row in report.lines("gone")] == ["reason not asked"]
    assert "reached the cap of 50 rows" in report.out


@pytest.mark.parametrize(
    ("before", "after", "complete"),
    [(3, 3, True), (2, 3, True), (3, 2, True), (4, 3, True), (4, 4, False), (2, 2, False)],
)
async def test_the_counts_must_agree_with_the_works_found(
    before: int,
    after: int,
    complete: bool,
    portal: Portal,
    published: Published,
    compare: Compare,
    two_pages: dict[str, dict[str, Any]],
) -> None:
    """The list may move while it is read, so the works found lie between the two counts."""
    portal.counts(before, after)
    report = await compare()
    assert report.code == (cli.EXIT_OK if complete else cli.EXIT_FAILED)
    assert ("INCOMPLETE" in report.out) is not complete
    assert f"counted {before} before and {after} after" in report.out
    assert len(report.documents("missing")) == 3  # the comparison itself goes on


@pytest.mark.parametrize(("failing", "gone"), [(0, 0), (1, 1)])
async def test_a_count_that_fails_ends_the_comparison(
    failing: int,
    gone: int,
    portal: Portal,
    published: Published,
    compare: Compare,
    two_pages: dict[str, dict[str, Any]],
) -> None:
    """The second count fails after the last page: the list was read to its end, so what is
    not in it is gone, but nobody was asked why."""
    await published.work(uuid(9), consolidation("02026R1738-20260724"), "de")

    def fail(query: str) -> int | None:
        return 403 if is_count(query) and sum(map(is_count, portal.queries)) > failing else None

    portal.fail = fail
    report = await compare()
    assert report.code == cli.EXIT_FAILED
    assert "INCOMPLETE" in report.out.splitlines()[0]
    assert is_count(portal.queries[-1])
    assert [row[3] for row in report.lines("gone")] == ["reason not asked"] * gone
    assert len(report.lines("not read")) == 3 * gone


# --- what it must not do -------------------------------------------------------------- #


async def test_it_writes_no_document_run_or_staged_row_and_no_raw_file(
    env: RunEnvironment, portal: Portal, published: Published, compare: Compare
) -> None:
    works = {uuid(n): consolidation(f"02024R{n:04}-20260101", "nl") for n in range(1, 4)}
    portal.works(works, listed=[uuid(1), uuid(2)])
    await published.work(uuid(1), works[uuid(1)], "nl")
    await published.work(uuid(3), works[uuid(3)], "nl")
    tables = (Source, Run, Work, Expression, RawSnapshot, StagedItem, Tombstone, ChangeEvent)

    async def sizes() -> list[int | None]:
        async with env.session_factory() as session:
            return [
                await session.scalar(select(func.count()).select_from(table)) for table in tables
            ]

    before = await sizes()
    report = await compare()
    assert report.code == cli.EXIT_OK
    assert (len(report.lines("missing")), len(report.lines("gone"))) == (1, 1)
    assert await sizes() == before
    assert isinstance(env.blobstore, InMemoryBlobStore)
    assert env.blobstore.writes == 0


async def test_it_does_not_ask_the_eu_while_a_run_does(
    env: RunEnvironment, portal: Portal, published: Published, compare: Compare
) -> None:
    async with source_lock(env.engine, published.source_id, "eu_cellar"):
        report = await compare()
    assert report.code == cli.EXIT_BUSY
    assert "already in progress" in report.err
    assert portal.queries == []


async def test_a_run_cannot_start_while_it_asks(
    env: RunEnvironment, portal: Portal, published: Published, compare: Compare
) -> None:
    held: list[bool] = []

    async def watching(request: httpx2.Request) -> httpx2.Response:
        try:
            async with source_lock(env.engine, published.source_id, "eu_cellar"):
                held.append(False)
        except Exception:
            held.append(True)
        return portal.handle(request)

    env.transport = httpx2.MockTransport(watching)
    portal.works({}, listed=[])
    assert (await compare()).code == cli.EXIT_OK
    assert held and all(held)


async def test_a_source_without_a_run_has_nothing_to_compare(
    env: RunEnvironment, portal: Portal, compare: Compare
) -> None:
    report = await compare()
    assert report.code == cli.EXIT_USAGE
    assert "has collected nothing" in report.err
    assert portal.queries == []
    async with env.session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(Source)) == 0


@pytest.mark.parametrize(
    ("args", "said"),
    [
        (["nope", "--route", CONSOLIDATED], "no source has that key"),
        (["nl_bwb", "--route", CONSOLIDATED], "nl_bwb cannot be compared"),
        (["eu_cellar", "--route", "feed"], "route feed of eu_cellar cannot be compared"),
        (["eu_cellar", "--route", "sparql-oj-by-date"], f"these can: {CONSOLIDATED}, {ACTS}"),
    ],
)
async def test_what_cannot_be_compared_is_refused_before_any_request(
    args: list[str],
    said: str,
    env: RunEnvironment,
    portal: Portal,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert await cli.main_async(["compare", *args]) == cli.EXIT_USAGE
    assert said in capsys.readouterr().err
    assert portal.queries == []


# --- the collector's part ------------------------------------------------------------- #


async def test_it_describes_a_work_as_a_run_would_collect_it(
    day_api: "CellarApi", online: "MakeCollector", kit: "type[Kit]"
) -> None:
    """The comparison and a run must agree on which documents a work gives."""
    ids = [*sorted({row["work"]["value"].rsplit("/", 1)[1] for row in day_api.rows}), uuid(1)]
    async with online(day_api) as collector:
        assert isinstance(collector, EuCellarCollector)
        described = {work.work: work for work in await collector.describe_works(ids)}
        skipped: dict[str, str] = {}
        refs = await collector._references(dict.fromkeys(ids), "sparql", Counter(), {}, skipped)
    assert set(described) == set(ids)
    collected: dict[str, dict[str, str]] = {}
    for ref in refs:
        work = str(ref.hints["cellar_id"])
        assert ref.language and ref.expression_native_id
        collected.setdefault(work, {})[ref.language] = ref.expression_native_id
    assert {w: d.documents for w, d in described.items() if d.documents} == collected
    assert {w: d.left_out for w, d in described.items() if d.left_out} == skipped
    assert collected and skipped


def test_the_standing_query_names_its_works_and_refuses_anything_else() -> None:
    query = standing_query([uuid(1), uuid(2)])
    assert f"cellar:{uuid(1)} cellar:{uuid(2)}" in query
    with pytest.raises(ValueError, match="not a CELLAR id"):
        standing_query(["} DROP"])


def test_a_batch_is_the_metadata_batch(eu_cellar: RegisteredSource) -> None:
    collector = eu_cellar.create()
    assert isinstance(collector, ComparesWorks)
    assert collector.describe_batch() == METADATA_BATCH


# --- the shared pace (W61) ------------------------------------------------------------- #

EU_HOST = "publications.europa.eu"


@pytest.fixture
def shared_pace(env: RunEnvironment, monkeypatch: pytest.MonkeyPatch) -> None:
    """The command as it runs in production: no clock of its own, so the pace is in Postgres."""
    monkeypatch.setattr(cli, "open_environment", lambda settings: replace(env, clock=None))


@pytest.mark.usefixtures("shared_pace", "published")
async def test_a_closed_portal_gets_no_request(
    env: RunEnvironment, portal: Portal, compare: Compare
) -> None:
    async with env.session_factory.begin() as session:
        session.add(
            FetchHost(host=EU_HOST, closed_at=NOW, closed_by="run 9", closed_reason="a bot check")
        )
    report = await compare()
    assert portal.queries == []
    assert report.code == 1
    assert "incomplete because the count before the list failed" in report.out
    assert "is closed" in report.out


@pytest.mark.usefixtures("shared_pace", "published")
async def test_a_bot_check_during_the_comparison_closes_the_portal(
    env: RunEnvironment, portal: Portal, compare: Compare
) -> None:
    portal.fail = lambda query: 403
    report = await compare()
    assert len(portal.queries) == 1
    assert report.code == 1
    async with env.session_factory() as session:
        host = await session.get_one(FetchHost, EU_HOST)
    assert host.closed_at is not None
    assert host.closed_by == "lawc compare eu_cellar"


# --- writing down what is missing (`--record`, W75) ----------------------------------------- #

RECORD = ("--record",)
DRY = ("--record", "--dry-run")


async def noted(env: RunEnvironment) -> list[MissingVersion]:
    async with env.session_factory() as session:
        query = select(MissingVersion).order_by(MissingVersion.native_id)
        return list(await session.scalars(query))


async def test_record_writes_a_row_for_each_missing_or_refused_document(
    env: RunEnvironment, portal: Portal, published: Published, compare: Compare
) -> None:
    held, refused, failed, untried = (uuid(n) for n in range(1, 5))
    versions = {
        held: consolidation("02005R0396-20080410", "nl", date_consolidated=["2008-04-10"]),
        refused: consolidation("02005R0396-20260819", "nl", date_consolidated=["2026-08-19"]),
        failed: consolidation("02005R0396-20250101", "nl", date_consolidated=["2025-01-01"]),
        untried: consolidation("02005R0396-20240101", "nl", date_consolidated=["2024-01-01"]),
    }
    portal.works(versions, listed=list(versions))
    await published.work(held, versions[held], "nl")
    stages = [[f"{refused}.nl", "parse", "d1"], [f"{failed}.nl", "fetch", "d2"]]
    tried = await published.run({"failed_expressions": stages})

    report = await compare(options=DRY)
    assert (report.code, await noted(env)) == (0, [])
    assert "missing versions it would write: 3" in report.out
    assert f"write\t{refused}.nl\t2026-08-19\t02005R0396-20260819\tnot_readable" in report.out

    report = await compare(options=RECORD)
    assert report.code == 0, report.err
    assert "missing versions written: 3" in report.out
    rows = await noted(env)
    assert [(row.native_id, row.reason.value) for row in rows] == [
        (f"{refused}.nl", "not_readable"),
        (f"{failed}.nl", "not_delivered"),
        (f"{untried}.nl", "not_collected"),
    ]
    assert {row.work_native_id for row in rows} == {"consolidated:32005R0396"}
    assert (rows[0].valid_from, rows[0].name) == (date(2026, 8, 19), "02005R0396-20260819")
    assert [(row.language, row.run_id) for row in rows] == [
        ("nl", tried),
        ("nl", tried),
        ("nl", None),
    ]


async def note(env: RunEnvironment, published: Published, *documents: str) -> None:
    async with env.session_factory.begin() as session:
        for document in documents:
            session.add(
                MissingVersion(
                    source_id=published.source_id,
                    native_id=document,
                    work_native_id="consolidated:X",
                    language=document[-2:],
                    valid_from=DAY,
                    reason=MissingReason.NOT_READABLE,
                )
            )


async def test_what_the_eu_seems_to_have_dropped_is_removed_only_by_name(
    env: RunEnvironment, portal: Portal, published: Published, compare: Compare
) -> None:
    """Listed without the language, or unknown to CELLAR. A version that only left the list (its
    law is no longer in force) still exists, and we still do not have it. A row goes only when
    the operator names it and the EU describes its work: an answer without anything about it
    can be a fault of the moment."""
    listed, unknown, left = (uuid(n) for n in range(1, 4))
    dates: dict[str, list[str]] = {"date_consolidated": ["2026-08-19"]}
    portal.works(
        {
            listed: consolidation("02005R0396-20260819", "nl", **dates),
            left: consolidation("02006R0001-20260819", "nl", **dates),
        },
        listed=[listed],
    )
    german, french, unheard, offered = f"{listed}.de", f"{listed}.fr", f"{unknown}.nl", f"{left}.nl"
    await note(env, published, german, french, unheard, offered)
    everything = [german, french, f"{listed}.nl", unheard, offered]

    report = await compare(options=RECORD)
    assert "missing versions the source seems to have dropped, kept: 3" in report.out
    for document in (german, french, unheard):
        assert f"dropped\t{document}\t" in report.out
    assert [row.native_id for row in await noted(env)] == everything

    named = ("--remove-dropped", german, unheard, offered)
    report = await compare(options=(*DRY, *named))
    assert "missing versions it would remove: 1" in report.out
    assert [row.native_id for row in await noted(env)] == everything

    report = await compare(options=(*RECORD, *named))
    assert "missing versions removed: 1" in report.out
    assert "missing versions the source seems to have dropped, kept: 2" in report.out
    assert "missing versions named and not removed: 2" in report.out
    assert f"removed\t{german}\t" in report.out
    assert f"not removed\t{unheard}\tthe source says nothing about its work" in report.out
    assert f"not removed\t{offered}\tno missing version that the source dropped" in report.out
    everything.remove(german)
    assert [row.native_id for row in await noted(env)] == everything


async def test_listed_works_that_the_source_does_not_describe_make_it_incomplete(
    env: RunEnvironment, portal: Portal, published: Published, compare: Compare, kit: "type[Kit]"
) -> None:
    """HTTP 200 with zero rows, for works the source listed a moment before."""
    works = {uuid(1): consolidation("02005R0396-20260819", "nl", date_consolidated=["2026-08-19"])}
    portal.works(works, listed=list(works))
    await note(env, published, f"{uuid(1)}.nl")
    portal.answer = lambda query: kit.sparql_answer([]) if is_metadata(query) else None
    report = await compare(options=(*RECORD, "--remove-dropped", f"{uuid(1)}.nl"))
    assert report.code == 1
    assert "1 listed works came back without a description" in report.out
    assert [row.native_id for row in await noted(env)] == [f"{uuid(1)}.nl"]


async def test_a_version_we_withdrew_is_not_written(
    env: RunEnvironment, portal: Portal, published: Published, compare: Compare
) -> None:
    works = {uuid(1): consolidation("02005R0396-20260819", "nl", date_consolidated=["2026-08-19"])}
    portal.works(works, listed=list(works))
    await published.work(uuid(1), works[uuid(1)], "nl")
    async with env.session_factory.begin() as session:
        expression_id = await session.scalar(select(Expression.id))
        session.add(Tombstone(expression_id=expression_id, reason=TombstoneReason.TAKEDOWN))
    report = await compare(options=RECORD)
    assert "missing versions written: 0" in report.out
    assert "missing versions withdrawn here, not written: 1" in report.out
    assert await noted(env) == []


async def test_nothing_is_written_after_the_run_lock_was_lost(
    env: RunEnvironment,
    portal: Portal,
    published: Published,
    compare: Compare,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A comparison takes over an hour. If its lock was lost, a run may have come and gone."""
    works = {uuid(1): consolidation("02005R0396-20260819", "nl", date_consolidated=["2026-08-19"])}
    portal.works(works, listed=list(works))

    async def lost(lock: SourceLock) -> bool:
        return True

    monkeypatch.setattr(SourceLock, "keep", lost)
    report = await compare(options=RECORD)
    assert (report.code, "the run lock was lost" in report.out) == (1, True)
    assert await noted(env) == []


async def test_an_incomplete_comparison_writes_nothing(
    env: RunEnvironment, portal: Portal, published: Published, compare: Compare
) -> None:
    works = {uuid(1): consolidation("02005R0396-20260819", date_consolidated=["2026-08-19"])}
    portal.works(works, listed=list(works))
    portal.fail = lambda query: 500 if is_metadata(query) else None
    report = await compare(options=RECORD)
    assert report.code == 1
    assert "nothing was written" in report.out
    assert await noted(env) == []


async def test_counts_that_disagree_add_rows_and_remove_none(
    env: RunEnvironment, portal: Portal, published: Published, compare: Compare
) -> None:
    """The EU counted 15,260 works, listed 15,243 and counted 15,247 within 19 minutes. Each row
    is a document that it listed and described, so a short list can only leave some out."""
    works = {uuid(1): consolidation("02005R0396-20260819", "nl", date_consolidated=["2026-08-19"])}
    portal.works(works, listed=list(works))
    portal.counts(3, 2)
    dropped, new = f"{uuid(1)}.de", f"{uuid(1)}.nl"
    await note(env, published, dropped)
    named = ("--remove-dropped", dropped)

    report = await compare(options=(*DRY, *named))
    assert "the source's counts disagree: rows would be added, none removed" in report.out
    assert "missing versions it would write: 1" in report.out
    assert "missing versions it would remove: 0" in report.out
    assert [row.native_id for row in await noted(env)] == [dropped]

    portal.counts(3, 2)
    report = await compare(options=(*RECORD, *named))
    assert (report.code, "INCOMPLETE" in report.out) == (1, True)
    assert "the source's counts disagree: rows are added, none removed" in report.out
    assert "missing versions written: 1" in report.out
    assert "missing versions removed: 0" in report.out
    assert f"not removed\t{dropped}\tthe source's counts disagree" in report.out
    assert [row.native_id for row in await noted(env)] == [dropped, new]


@pytest.mark.parametrize("fault", ["request", "description", "lock"])
async def test_another_fault_beside_counts_that_disagree_writes_nothing(
    env: RunEnvironment,
    portal: Portal,
    published: Published,
    compare: Compare,
    kit: "type[Kit]",
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    works = {
        uuid(n): consolidation(f"02005R0396-2026081{n}", "nl", date_consolidated=[f"2026-08-1{n}"])
        for n in (1, 2)
    }
    portal.works(works, listed=list(works))
    portal.counts(4, 3)
    if fault == "request":
        portal.fail = lambda query: 500 if is_metadata(query) else None
    elif fault == "description":
        portal.answer = lambda query: kit.sparql_answer([]) if is_metadata(query) else None
    else:

        async def lost(lock: SourceLock) -> bool:
            return True

        monkeypatch.setattr(SourceLock, "keep", lost)
    report = await compare(options=RECORD)
    assert report.code == 1
    assert "the counts do not agree" in report.out
    assert "nothing was written, because the comparison is incomplete" in report.out
    assert "rows are added" not in report.out
    assert await noted(env) == []


async def test_a_document_without_a_date_is_counted_and_not_written(
    env: RunEnvironment, portal: Portal, published: Published, compare: Compare
) -> None:
    """The document's own date is not the start of the version: a missing row is better than a
    wrong date."""
    works = {
        uuid(1): consolidation("02005R0396-20260819", "nl"),
        uuid(2): consolidation("02005R0396-20260820", "nl", date_document=["2005-02-23"]),
    }
    portal.works(works, listed=list(works))
    report = await compare(options=RECORD)
    assert "without a date, not written: 2" in report.out
    assert await noted(env) == []


@pytest.mark.parametrize("options", [("--dry-run",), ("--remove-dropped", "a.nl")])
async def test_the_other_options_need_record(
    compare: Compare, published: Published, options: tuple[str, ...]
) -> None:
    report = await compare(options=options)
    assert (report.code, "goes with --record" in report.err) == (2, True)

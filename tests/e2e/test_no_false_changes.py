"""W20 (F4): a broken parse, a metadata re-ingest or a partial outage publishes no change.

The claim under test: "without run quarantine and content-hash change tests, metadata
re-ingests and broken parsers reach clients as false changes"; with W6 (stage, judge,
publish; hashes) and W10 (the health evaluator) in place, they do not.

End to end on a private Postgres database, nothing mocked inside lawc: the real nl_bwb
collector discovers and fetches through the fetch layer from a mock of the BWB's two
hosts (`tests/collectors/nl_bwb/conftest.py`), and `run_pipeline` stages, judges with
`default_verdict_provider()` (W10's `HealthEvaluator`) and publishes (W6).

**The recorded documents.** The seven BWB toestand files recorded on 2026-12-14 (the
nl_bwb golden fixtures' raw files, byte for byte): the Grondwet, Burgerlijk Wetboek
Boek 1, three toestanden of `BWBR0039792` (two starting the same day), a treaty and
`BWBR0051895`. Five regulations, seven documents. SRU lists them (`sru_response`, the
recorded shape); each manifest lists them with the file's real SHA-512, which the fetch
layer checks, and the recorded `tijdstip_laatste_wijziging`. No event file (a 301 to the
repository root, as on a weekend), so SRU is the signal.

**The baseline.** Run 1 publishes the seven documents. W10 compares a run's volume with
the source's earlier publishable runs on the same weekday, but only once there are 3
(`health_baseline_min_runs`); until then nl_bwb's `source.toml` band applies, whose
`volume_min` is 0, so half the documents missing would pass. The test therefore seeds
three earlier runs, copies of run 1's row (its volume, counts and statistics), started
one, two and three weeks before it at the same Amsterdam wall-clock time: what three
weeks of the same recorded day would have left. Fault 3 then meets a real baseline of
four runs of 7 (run 1 and the three copies). `test_without_a_baseline_...` shows what
the band does instead.

**Counting.** `change_event` rows written by the fault's run (all rows, so a row without
a run would count too), and webhook jobs. Webhooks (W15) are not on main yet, so "webhook
jobs" are procrastinate jobs: every `procrastinate_jobs` row created after the fault's
run started (ids above the highest before it), whatever its task. Each test prints a
summary line, `W20 fault=... verdict=... change_events=... jobs=...` (`pytest -s`), and
puts it in its assertion messages.
"""

import dataclasses
import hashlib
import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select, text

from lawc.collectors.base import NormalizedDocument, RawSnapshot
from lawc.collectors.nl_bwb.collector import NlBwbCollector
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import (
    ChangeEvent,
    Expression,
    ProvisionVersion,
    Run,
    RunKind,
    RunStatus,
    RunVerdict,
    Tombstone,
)
from lawc.pipeline import PipelineOutcome, release_run, run_pipeline
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.collectors.nl_bwb.conftest import BwbApi, Kit
    from tests.collectors.nl_op.conftest import Kit as OpKit
    from tests.e2e.conftest import MakeEnvironment

FIXTURES = (
    Path(__file__).resolve().parents[2] / "src" / "lawc" / "collectors" / "nl_bwb" / "fixtures"
)
DAY = date(2026, 12, 11)
SINCE = datetime(2026, 12, 11, tzinfo=UTC)
QUERY = "dcterms.modified>=2026-12-11"
# (golden fixture, BWB-id, toestand label), in the order SRU lists them.
DOCUMENTS = (
    ("grondwet", "BWBR0001840", "2023-02-22_0"),
    ("bw1", "BWBR0002656", "2025-07-05_0"),
    ("regulation_v0", "BWBR0039792", "2026-08-11_0"),
    ("regulation_v1", "BWBR0039792", "2026-08-11_1"),
    ("regulation_latest", "BWBR0039792", "2026-12-05_0"),
    ("treaty", "BWBV0001716", "2026-06-25_0"),
    ("closed_later", "BWBR0051895", "2025-12-05_0"),
)
# History: the correction of BWBR0039792's first toestand, found after the later one.
MIDDLE = ("regulation_v1", "BWBR0039792", "2026-08-11_1")
# Fault 3: SRU stops listing two of the five regulations, four of the seven documents.
OUTAGE = frozenset({"BWBR0002656", "BWBR0039792"})
# Fault 2: the source re-ingests every regulation the next night; only its dates move.
REINGESTED_ON = "2026-12-12"
REINGESTED_AT = "2026-12-12T03:12:00+01:00"


def raw(case: str) -> bytes:
    return (FIXTURES / f"{case}.raw.xml").read_bytes()


def recorded_ref(case: str) -> dict[str, Any]:
    """The golden fixture's recorded reference: its manifest dates and last-modified time."""
    ref: dict[str, Any] = json.loads((FIXTURES / f"{case}.meta.json").read_bytes())["ref"]
    return ref


Document = tuple[str, str, str]


def sru_rows(
    *, without: frozenset[str] = frozenset(), documents: Sequence[Document] = DOCUMENTS
) -> list[dict[str, str]]:
    rows = []
    for case, bwb_id, label in documents:
        if bwb_id not in without:
            dates = recorded_ref(case)["hints"]
            rows.append(
                {
                    "id": bwb_id,
                    "label": label,
                    "start": dates["inwerkingtreding"],
                    "end": dates["einddatum"],
                }
            )
    return rows


def manifests(
    kit: "type[Kit]",
    *,
    modified: str | None = None,
    documents: Sequence[Document] = DOCUMENTS,
    modified_middle: str | None = None,
    middle: bytes | None = None,
) -> dict[str, bytes]:
    """One manifest per regulation, listing its recorded toestanden with their SHA-512
    and, unless `modified` overrides it, their recorded last-modified time
    (`modified_middle` and `middle`, its bytes, override them for `MIDDLE` alone)."""
    rows: dict[str, list[dict[str, Any]]] = {}
    for document in documents:
        case, bwb_id, label = document
        ref = recorded_ref(case)
        stamp = modified_middle if document == MIDDLE and modified_middle else modified
        rows.setdefault(bwb_id, []).append(
            {
                "label": label,
                "start": ref["hints"]["inwerkingtreding"],
                "end": ref["hints"]["einddatum"],
                "modified": stamp or ref["source_modified"],
                "sha512": hashlib.sha512(
                    middle if document == MIDDLE and middle else raw(case)
                ).hexdigest(),
            }
        )
    return {bwb_id: kit.manifest_xml(bwb_id, expressions) for bwb_id, expressions in rows.items()}


def recorded_api(kit: "type[Kit]") -> "BwbApi":
    return kit.Api(
        files={f"{bwb_id}/{label}": raw(case) for case, bwb_id, label in DOCUMENTS},
        manifests=manifests(kit),
        sru={(QUERY, 1): kit.sru_response(sru_rows())},
    )


@dataclass(frozen=True)
class Tally:
    """What a fault's run did: its verdict, and what it wrote that a client would see."""

    fault: str
    outcome: PipelineOutcome
    change_events: int
    jobs: int
    expressions: tuple[int, int]  # rows before, after
    provision_versions: tuple[int, int]

    @property
    def verdict(self) -> RunVerdict:
        return self.outcome.publish.verdict

    @property
    def line(self) -> str:
        return (
            f"W20 fault={self.fault} verdict={self.verdict.value} "
            f"change_events={self.change_events} jobs={self.jobs} "
            f"discovered={self.outcome.run.discovered} reason={self.outcome.publish.reason!r}"
        )


class Scenario:
    """The recorded day, run 1, the seeded baseline, then one fault at a time."""

    def __init__(
        self, env: RunEnvironment, api: "BwbApi", kit: "type[Kit]", source: RegisteredSource
    ) -> None:
        self.env, self.api, self.kit, self.source = env, api, kit, source

    def list_in_sru(self, rows: list[dict[str, str]], *, modified: str | None = None) -> None:
        body = self.kit.sru_response(rows)
        if modified is not None:
            body = body.replace(
                b"<dcterms:modified>2026-12-11</dcterms:modified>",
                f"<dcterms:modified>{modified}</dcterms:modified>".encode(),
            )
        self.api.sru[(QUERY, 1)] = body

    async def run(self) -> PipelineOutcome:
        return await run_pipeline(self.env, self.source, since=SINCE)

    async def baseline(self, *, weeks: int = 3) -> PipelineOutcome:
        first = await self.run()
        assert first.run.status == "succeeded", first.run.error
        assert first.run.discovered == len(DOCUMENTS)
        assert first.run.fetched == len(DOCUMENTS)
        assert first.publish.verdict is RunVerdict.PUBLISHABLE, first.publish.reason
        assert first.publish.events > 0  # the five regulations are new: `added` and more
        await self.seed(first.run.run_id, weeks=weeks)
        return first

    async def seed(self, run_id: int, *, weeks: int) -> None:
        """Copies of run `run_id`, started 1..`weeks` weeks earlier (Amsterdam time)."""
        zone = ZoneInfo(self.source.config.schedule.timezone)
        async with self.env.session_factory.begin() as session:
            run = await session.get(Run, run_id)
            assert run is not None and run.finished_at is not None
            local = run.started_at.astimezone(zone)
            for week in range(1, weeks + 1):
                started = local - timedelta(weeks=week)  # wall-clock: the same weekday
                session.add(
                    Run(
                        source_id=run.source_id,
                        kind=RunKind.SCHEDULED,
                        status=RunStatus.SUCCEEDED,
                        verdict=RunVerdict.PUBLISHABLE,
                        verdict_reason=f"seeded by W20: run {run_id}, {week} week(s) earlier",
                        started_at=started,
                        finished_at=started + (run.finished_at - run.started_at),
                        discovered_count=run.discovered_count,
                        fetched_count=run.fetched_count,
                        parsed_count=run.parsed_count,
                        failed_count=run.failed_count,
                        changed_count=0,
                        schema_versions=dict(run.schema_versions),
                        stats=dict(run.stats),
                    )
                )

    async def fault(self, name: str) -> Tally:
        return await run_fault(name, self.env, self.run)


async def _counts(env: RunEnvironment) -> tuple[int, int, int, int]:
    async with env.session_factory() as session:
        events = await session.scalar(select(func.count()).select_from(ChangeEvent))
        jobs = await session.scalar(text("SELECT coalesce(max(id), 0) FROM procrastinate_jobs"))
        expressions = await session.scalar(select(func.count()).select_from(Expression))
        versions = await session.scalar(select(func.count()).select_from(ProvisionVersion))
    return int(events or 0), int(jobs or 0), int(expressions or 0), int(versions or 0)


async def run_fault(
    name: str, env: RunEnvironment, run: Callable[[], Awaitable[PipelineOutcome]]
) -> Tally:
    """Run the fault's pipeline run, count what it wrote, and print the summary line."""
    events, last_job, expressions, versions = await _counts(env)
    outcome = await run()
    assert outcome.run.status == "succeeded", outcome.run.error
    events_after, _, expressions_after, versions_after = await _counts(env)
    async with env.session_factory() as session:
        jobs = await session.scalar(
            text("SELECT count(*) FROM procrastinate_jobs WHERE id > :last"), {"last": last_job}
        )
    tally = Tally(
        fault=name,
        outcome=outcome,
        change_events=events_after - events,
        jobs=int(jobs or 0),
        expressions=(expressions, expressions_after),
        provision_versions=(versions, versions_after),
    )
    print(tally.line)  # the summary the lead quotes (`pytest -s`)
    return tally


@pytest.fixture
def scenario(
    make_env: "MakeEnvironment",
    bwb_kit: "type[Kit]",
    nl_bwb: RegisteredSource,
    pin_today: Callable[[date], None],
) -> Scenario:
    pin_today(DAY)
    api = recorded_api(bwb_kit)
    return Scenario(make_env(api.transport()), api, bwb_kit, nl_bwb)


def assert_nothing_published(tally: Tally) -> None:
    assert tally.change_events == 0, tally.line
    assert tally.jobs == 0, tally.line
    assert tally.outcome.publish.events == 0, tally.line


def assert_quarantined(tally: Tally) -> None:
    assert tally.verdict is RunVerdict.QUARANTINED, tally.line
    assert not tally.outcome.publish.published, tally.line
    # Quarantine rolls the run's writes back: no version, no provision text.
    assert tally.expressions[0] == tally.expressions[1], tally.line
    assert tally.provision_versions[0] == tally.provision_versions[1], tally.line


# --- the three faults ---------------------------------------------------------------- #


def blank_every_provision(monkeypatch: pytest.MonkeyPatch) -> None:
    """A portal redesign the parser does not know: every article parses to empty text."""
    parse = NlBwbCollector.parse

    def blanked(self: NlBwbCollector, raw: RawSnapshot) -> NormalizedDocument:
        document = parse(self, raw)
        provisions = tuple(p.model_copy(update={"text": ""}) for p in document.provisions)
        return document.model_copy(update={"provisions": provisions})

    monkeypatch.setattr(NlBwbCollector, "parse", blanked)


async def test_fault_1_a_parser_that_blanks_every_article_is_quarantined(
    scenario: Scenario, monkeypatch: pytest.MonkeyPatch
) -> None:
    await scenario.baseline()
    blank_every_provision(monkeypatch)
    tally = await scenario.fault("1-blank-text")
    assert tally.outcome.run.discovered == len(DOCUMENTS), tally.line
    assert_quarantined(tally)
    assert "provisions.text is blank" in tally.outcome.publish.reason, tally.line
    assert_nothing_published(tally)


async def test_fault_2_a_metadata_only_reingest_changes_nothing(scenario: Scenario) -> None:
    await scenario.baseline()
    # The same files; SRU's dcterms.modified and the manifests' last-modified move on.
    scenario.list_in_sru(sru_rows(), modified=REINGESTED_ON)
    scenario.api.manifests.update(manifests(scenario.kit, modified=REINGESTED_AT))
    tally = await scenario.fault("2-metadata-reingest")
    assert tally.outcome.run.discovered == len(DOCUMENTS), tally.line
    assert tally.outcome.run.fetched == len(DOCUMENTS), tally.line
    # Any verdict will do: nothing to publish. (It is publishable: the run is healthy.)
    assert tally.verdict is RunVerdict.PUBLISHABLE, tally.line
    changes = tally.outcome.publish.changes
    assert changes.changed == 0 and changes.new_versions == 0, tally.line
    assert changes.unchanged + changes.metadata_updates == len(DOCUMENTS), tally.line
    assert tally.expressions[0] == tally.expressions[1], tally.line
    assert_nothing_published(tally)


async def test_fault_3_half_the_documents_missing_is_quarantined(scenario: Scenario) -> None:
    await scenario.baseline()
    scenario.list_in_sru(sru_rows(without=OUTAGE))
    tally = await scenario.fault("3-partial-outage")
    assert tally.outcome.run.discovered == 3, tally.line  # 4 of 7 missing
    assert_quarantined(tally)
    assert "volume" in tally.outcome.publish.reason, tally.line
    assert_nothing_published(tally)
    # Nothing withdrawn either: a missing document is never read as a removal.
    async with scenario.env.session_factory() as session:
        assert (await session.scalars(select(Tombstone))).all() == []


async def test_without_a_baseline_a_partial_outage_publishes_but_changes_nothing(
    scenario: Scenario,
) -> None:
    """What fault 3 meets in a source's first three weeks: the band (`volume_min = 0`)
    lets the run publish. It still writes no event: W6 never reads a missing document as
    removed. The baseline is what makes fault 3 a test of the volume check."""
    await scenario.baseline(weeks=0)
    scenario.list_in_sru(sru_rows(without=OUTAGE))
    tally = await scenario.fault("3-partial-outage-no-baseline")
    assert tally.outcome.run.discovered == 3, tally.line
    assert tally.verdict is RunVerdict.PUBLISHABLE, tally.line
    assert_nothing_published(tally)


# --- nl_op: a replacement read half-way is not a withdrawal -------------------------- #

OP_VICTIM = "stcrt-2026-29643"
OP_OTHERS = [f"stcrt-2026-2{n:04d}" for n in range(9001, 9030)]  # 29 stand-in notices


async def test_a_replacement_read_half_way_withdraws_nothing(
    make_env: "MakeEnvironment",
    op_kit: "type[OpKit]",
    nl_op: RegisteredSource,
    pin_today: Callable[[date], None],
) -> None:
    """The repository replaces a publication by removing its manifestations and adding
    them again (recorded: `h-tk-20252026-57-6` on 2026-12-14, two seconds apart). A run
    that reads the event file in between sees only the `Verwijderd`.

    Run 1 publishes thirty Staatscourant notices (`OP_VICTIM` and 29 stand-ins: the
    Staatscourant golden fixture's XML and recorded metadata under each identifier), so
    one withdrawal would be 3% of the collection, under nl_op's change threshold of 5%:
    W6's hold rule would not stop a false `withdrawn`. Run 2 reads an event file holding
    only the victim's three `Verwijderd` lines, copied from the recorded event file of
    2026-12-11 (xml, html and odt removed; the metadata removed and added back), while its
    XML still answers 200.
    """
    api = op_kit.Api()
    events = []
    for n, identifier in enumerate([OP_VICTIM, *OP_OTHERS]):
        api.files[identifier] = op_kit.fixture_raw("stcrt_rectification")
        api.metadata[identifier] = op_kit.recorded("metadata-stcrt-2026-24909-n1.xml").replace(
            b'content="stcrt-2026-24909-n1"', f'content="{identifier}"'.encode()
        )
        events += op_kit.published("stcrt", "2026", identifier, f"09:{n:02d}:00+01:00")
    api.events["2026-12-10"] = op_kit.event_file("2026-12-10", events)
    env = make_env(api.transport())

    pin_today(date(2026, 12, 10))
    first = await run_pipeline(env, nl_op, since=datetime(2026, 12, 10, tzinfo=UTC))
    assert first.publish.verdict is RunVerdict.PUBLISHABLE, first.publish.reason
    assert first.run.fetched == 30

    recorded = op_kit.recorded("events-2026-12-11.xml").decode()
    victim = [line for line in recorded.splitlines() if f"/{OP_VICTIM}/1/" in line]
    assert [line for line in victim if "/1/xml" in line][-1].endswith('action="Verwijderd" />')
    header, _, _ = recorded.partition("\n  <event")
    api.events["2026-12-11"] = "\n".join([header, *victim, "</events>"]).encode()

    pin_today(date(2026, 12, 11))
    tally = await run_fault(
        "op-replacement-half-way",
        env,
        lambda: run_pipeline(env, nl_op, since=datetime(2026, 12, 11, tzinfo=UTC)),
    )
    assert tally.outcome.run.withdrawn == 0, tally.line
    assert tally.verdict is RunVerdict.PUBLISHABLE, tally.line  # healthy: nothing to hide
    assert_nothing_published(tally)
    async with env.session_factory() as session:
        assert (await session.scalars(select(Tombstone))).all() == []


# --- history: a version found after a later one emits nothing ------------------------ #


async def test_a_backfilled_middle_version_emits_nothing(scenario: Scenario) -> None:
    """`BWBR0039792` has three recorded toestanden: `2026-08-11_0`, its correction
    `2026-08-11_1` (same start) and `2026-12-05_0`. Run 1 publishes the recorded day
    without the correction: the manifest does not list it yet. A day later the source
    lists it (a backfill, or a re-ingestion: SRU names it, its manifest entry is new).
    It starts before `2026-12-05_0`, already published and in force on the run's date
    (the run starts on the real clock, after 2026-12-05), so it is history: stored,
    served as of its dates, and no event.

    The recorded `_1` has the same provisions as `_0`, so a diff against `_0` would find
    nothing and the test would prove nothing. The middle version is therefore **derived,
    not recorded**: `_1`'s file with one phrase of Artikel 2 edited ("een vergoeding" to
    "een hogere vergoeding"), its manifest hash computed from the derived bytes. Diffed
    against `_0`, as before W20, it emits a `modified` event for a text that
    `2026-12-05_0` has already superseded.

    A held run is released here as an operator would after review, so the count is what
    would reach clients either way.
    """
    without = [d for d in DOCUMENTS if d != MIDDLE]
    scenario.api.manifests.update(manifests(scenario.kit, documents=without))
    scenario.list_in_sru(sru_rows(documents=without))
    first = await scenario.run()
    assert first.publish.verdict is RunVerdict.PUBLISHABLE, first.publish.reason
    assert first.run.fetched == len(without)

    # The next day: the manifest lists the correction, modified that day; SRU names it.
    middle = raw(MIDDLE[0]).replace(
        b"een vergoeding toegekend", b"een hogere vergoeding toegekend", 1
    )
    assert middle != raw(MIDDLE[0])
    scenario.api.files[f"{MIDDLE[1]}/{MIDDLE[2]}"] = middle
    scenario.api.manifests.update(
        manifests(scenario.kit, modified_middle=REINGESTED_AT, middle=middle)
    )
    query = "dcterms.modified>=2026-12-12"
    scenario.api.sru[(query, 1)] = scenario.kit.sru_response(sru_rows(documents=[MIDDLE]))

    async def run_and_release() -> PipelineOutcome:
        outcome = await run_pipeline(
            scenario.env, scenario.source, since=datetime(2026, 12, 12, tzinfo=UTC)
        )
        if outcome.publish.verdict is RunVerdict.HELD:
            released = await release_run(scenario.env.session_factory, outcome.run.run_id)
            return dataclasses.replace(outcome, publish=released)
        return outcome

    tally = await run_fault("history-middle-version", scenario.env, run_and_release)
    assert tally.outcome.run.fetched == 1, tally.line
    assert tally.outcome.publish.changes.historical == 1, tally.line
    assert tally.verdict is RunVerdict.PUBLISHABLE, tally.line
    assert_nothing_published(tally)
    assert tally.expressions[1] == tally.expressions[0] + 1, tally.line  # stored

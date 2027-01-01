"""What the email says about a missing document must be true: from the rows to the text.

Each case is one where a sentence was wrong once (the reviews of 1 January 2027).
"""

from collections.abc import Iterable
from dataclasses import replace
from datetime import date
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import text as sql
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from lawc.collectors.registry import RegisteredSource
from lawc.db.models import (
    Expression,
    RawSnapshot,
    RunVerdict,
    Source,
    Tombstone,
    TombstoneReason,
    Work,
)
from lawc.db.models.fetch import FetchHost
from lawc.digest import collect
from lawc.digest.render import text
from lawc.digest.view import build

if TYPE_CHECKING:
    from tests.digest.digest_helpers import AT, HOST, HOUR
    from tests.digest.test_digest_collect import Sessions, _read, _run
else:  # pytest puts this folder on the path, not the repository
    from digest_helpers import AT, HOST, HOUR
    from test_digest_collect import Sessions, _read, _run

ID = "b52403d1-f4aa-11f1-a9c0-01aa75ed71a1"
LAW = "consolidated:32005R0396"
NAME = "Regulation (EC) No 396/2005 (32005R0396)"
REFUSED = "It will not come until the portal changes it or our reader can take it."
Text = tuple[str, str, date]
"""A text that we have: its id, its language and the day it starts on."""


class Portal:
    """A source of the email with its rows."""

    def __init__(
        self, sessions: Sessions, like: RegisteredSource, key: str, **schedule: Any
    ) -> None:
        config = like.config
        config = config.model_copy(
            update={"key": key, "schedule": config.schedule.model_copy(update=schedule)}
        )
        self.sessions, self.source = sessions, replace(like, key=key, config=config)

    async def add(self) -> "Portal":
        async with self.sessions.begin() as session:
            row = Source(key=self.source.key, name="x", jurisdiction="eu")
            session.add(row)
            await session.flush()
            self.id = row.id
        return self

    async def have(self, law: str, *texts: Text, ago: float = 90) -> int:
        """We have these texts of a law, since `ago` hours before the email."""
        async with self.sessions.begin() as session:
            await session.merge(RawSnapshot(sha256="a" * 64, blob_key="a", size_bytes=1))
            work = Work(
                source_id=self.id,
                jurisdiction="eu",
                native_id=law,
                type="x",
                created_at=AT - ago * HOUR,
            )
            session.add(work)
            await session.flush()
            for document, language, start in texts:
                session.add(
                    Expression(
                        work_id=work.id,
                        native_id=document,
                        language=language,
                        title="Regulation (EC) No 396/2005 of the European Parliament",
                        valid_from=start,
                        source_declared=True,
                        authoritative=True,
                        observed_at=AT - ago * HOUR,
                        source_url="https://x.test",
                        retrieved_at=AT - ago * HOUR,
                        raw_sha256="a" * 64,
                        source_format="x",
                    )
                )
            return work.id

    async def ran(self, ago: float, stats: dict[str, Any], failed: int = 0, **more: Any) -> None:
        await _run(self.sessions, self.id, ago, stats=stats, failed_count=failed, **more)

    async def email(self) -> str:
        return text(build(await _read(self.sessions, self.source)))


@pytest.fixture
async def eu(sessions: Sessions, source: RegisteredSource) -> Portal:
    return await Portal(sessions, source, "eu_cellar", look_back_days=14).add()


@pytest.fixture
async def dutch(sessions: Sessions, source: RegisteredSource) -> Portal:
    return await Portal(sessions, source, "nl_op", overlap_hours=48).add()


def failures(*rows: tuple[str, str, str, str], stage: str = "parse") -> dict[str, Any]:
    """What a run says of documents that failed: the id, law, language and first day of each."""
    return {
        "failed_expressions": [[row[0], stage, "d"] for row in rows],
        "failed_versions": [[*row, None, "not_readable"] for row in rows],
    }


def in_languages(languages: Iterable[str], start: str) -> dict[str, Any]:
    return failures(*((f"{ID}.{language}", LAW, language, start) for language in languages))


@pytest.mark.parametrize("fault", ["a row of another shape", "a query that fails"])
async def test_the_email_goes_without_the_missing_documents_when_they_cannot_be_read(
    eu: Portal, fault: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """It says so, and has all the rest: also what is read after them."""
    stats = in_languages(["en"], "2026-11-01")
    if fault == "a query that fails":

        async def fails(session: AsyncSession, *_: Any) -> None:
            await session.execute(sql("SELECT 1 / 0"))

        monkeypatch.setattr(collect, "_held", fails)
    else:
        stats["failed_expressions"] = 3
    await eu.ran(4.5, stats, 1)
    await eu.ran(4, {}, verdict=RunVerdict.HELD, verdict_reason="x")
    async with eu.sessions.begin() as session:
        session.add(FetchHost(host=HOST, closed_at=AT - HOUR, closed_by="x", closed_reason="x"))
    said = await eu.email()
    assert "Server: the missing documents could not be read" in said
    assert "logs --since 26h worker" in said and "1 document missing" not in said
    assert "run held for review" in said and "the portal is closed" in said
    (record,) = (r for r in caplog.records if "missing documents" in r.getMessage())
    assert record.levelname == "ERROR" and record.exc_info


async def test_the_changes_of_a_document_are_found_by_the_index(
    eu: Portal, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without it each query read every change that there is: 23 seconds on the server. Here the
    tables are empty, so reading a whole table is made dear."""
    plans: list[str] = []
    async with eu.sessions.begin() as session:
        await session.execute(sql("SET LOCAL enable_seqscan = off"))
        execute = session.execute

        async def explained(query: Any) -> Any:
            connection = await session.connection()
            plan = query.compile(dialect=connection.dialect, compile_kwargs={"literal_binds": True})
            lines = await _lines(connection, f"EXPLAIN {plan}")
            plans.append("\n".join(lines))
            return await execute(query)

        monkeypatch.setattr(session, "execute", explained)
        await collect._held(session, "eu_cellar", [ID])
    assert len(plans) == 2
    for plan in plans:
        assert "ix_change_event_work_id_id" in plan, plan


async def _lines(connection: AsyncConnection, query: str) -> Iterable[str]:
    return (await connection.exec_driver_sql(query)).scalars().all()


async def test_a_refused_file_can_come_when_the_portal_changes_it(eu: Portal) -> None:
    """The look-back tries it again when the portal describes it in another way."""
    await eu.ran(4.5, in_languages(["en"], "2026-11-01"), 1)
    said = await eu.email()
    assert "by itself" not in said and f"could not be read. {REFUSED}" in said


async def test_a_version_of_a_day_to_come_makes_nothing_out_of_date(eu: Portal) -> None:
    await eu.have(LAW, ("held.en", "en", date(2026, 1, 1)))
    await eu.ran(4.5, in_languages(["en"], "2030-01-01"), 1)
    said = await eu.email()
    assert "a newer version of 1 document is missing" in said and "up to date" not in said
    assert "the version of 1 January 2030 in English" in said
    assert "The newest version that we have is of 1 January 2026." in said


async def test_what_only_the_look_back_could_not_collect_is_in_the_email(eu: Portal) -> None:
    """A run does not count these with its own."""
    back = in_languages(["en"], "2026-11-01") | {"failed": 1}
    await eu.ran(4.5, {"look_back": back})
    assert "1 document missing" in await eu.email()


async def test_a_law_is_one_line_also_when_we_never_had_some_languages(eu: Portal) -> None:
    await eu.have(LAW, ("h.en", "en", date(2026, 1, 1)), ("h.nl", "nl", date(2020, 1, 1)))
    await eu.ran(4.5, in_languages(["en", "nl", "de", "fr"], "2026-11-01"), 4)
    said = await eu.email()
    assert said.count(NAME) == 1 and "a newer version of 1 document is missing" in said
    assert "in 4 languages could not be read." in said and "that we have" not in said


@pytest.mark.parametrize(
    ("held", "missing", "same"),
    [
        ({"en": 2020, "nl": 2020}, ["en"], True),
        ({"en": 2020, "nl": 2020}, ["en", "nl"], True),
        ({"en": 2020, "nl": 2026}, ["en"], False),
        ({"en": 2020}, ["en", "de"], False),
        ({"en": 2020}, ["de"], False),
    ],
    ids=["one of two", "both", "another is newer", "never had one", "never had it"],
)
async def test_what_we_have_is_told_when_it_is_the_same_in_every_language(
    eu: Portal, held: dict[str, int], missing: list[str], same: bool
) -> None:
    await eu.have(LAW, *((f"h.{code}", code, date(year, 1, 1)) for code, year in held.items()))
    await eu.ran(4.5, in_languages(missing, "2026-11-01"), len(missing))
    said = await eu.email()
    assert ("The newest version that we have is of 1 January 2020." in said) is same
    assert ("that we have" in said) is same


async def test_a_document_that_came_has_the_name_of_its_law(eu: Portal) -> None:
    """Storing it removes what the table of missing versions said about it."""
    await eu.ran(28.5, {"unpublished": {"missing": [f"{ID}.en"]}})
    await eu.have(LAW, (f"{ID}.en", "en", date(2026, 11, 1)), ago=3)
    said = await eu.email()
    assert "[Resolved]" in said and "without a number" not in said
    assert f"{NAME}: we have the version of 1 November 2026 in English now." in said


async def test_a_document_that_we_have_and_that_was_listed_once_may_have_changed(
    eu: Portal,
) -> None:
    await eu.have(LAW, (f"{ID}.en", "en", date(2026, 11, 1)))
    await eu.ran(4.5, {"unpublished": {"missing": [f"{ID}.en"]}})
    said = await eu.email()
    assert "1 document may have changed" in said
    which = "the version of 1 November 2026 in English"
    listed = "was listed by the portal once, and not since; it may have changed."
    assert f"{NAME}: {which} {listed}" in said


async def test_of_a_withdrawn_law_we_have_nothing(eu: Portal) -> None:
    law = await eu.have(LAW, (f"{ID}.en", "en", date(2026, 1, 1)))
    async with eu.sessions.begin() as session:
        session.add(Tombstone(work_id=law, reason=TombstoneReason.SOURCE_WITHDRAWN))
    await eu.ran(4.5, in_languages(["en"], "2026-01-01"), 1)
    said = await eu.email()
    assert "1 document missing" in said
    assert "may have changed" not in said and "that we have" not in said


async def test_a_second_text_of_one_day_is_newer(
    sessions: Sessions, source: RegisteredSource
) -> None:
    laws = await Portal(sessions, source, "nl_bwb").add()
    await laws.have("BWBR0030197", ("BWBR0030197_2026-11-01_0", "nl", date(2026, 11, 1)))
    failed = {"failed_expressions": [["BWBR0030197_2026-11-01_1", "parse", "d"]]}
    await laws.ran(4.5, failed, 1)
    said = await laws.email()
    assert "a newer version of 1 document is missing" in said
    assert "the version of 1 November 2026 could not be read." in said
    assert "that we have" not in said
    two = failed["failed_expressions"] + [["BWBR0030197_2027-01-01_0", "parse", "d"]]
    await laws.ran(4, {"failed_expressions": two}, 2)
    said = await laws.email()
    assert "2 versions, the newest of 1 January 2027, could not be read." in said
    assert "The newest version that we have is of 1 November 2026." in said


@pytest.mark.parametrize(
    ("stage", "reason", "portal"),
    [
        ("host_not_allowed", "x.test is not a host of this source", False),
        ("hash_mismatch", "the file is not the one that the portal describes", False),
        ("fetch", "ValueError: a fault in our collector", False),
        ("fetch", "", False),
        ("fetch", "fetch throttled for https://x.test/a: 503", True),
        (
            "fetch",
            "fetch error for https://x.test/a: no temporary file for the response body: x",
            False,
        ),
        ("web_page", "a notice of maintenance", True),
    ],
)
async def test_the_portal_is_named_only_for_what_it_did(
    eu: Portal, stage: str, reason: str, portal: bool
) -> None:
    """A full disk is ours too."""
    failed = failures((f"{ID}.en", LAW, "en", "2026-11-01"), stage=stage)
    told = {"native_id": LAW, "expression_native_id": f"{ID}.en", "stage": stage, "reason": reason}
    await eu.ran(4.5, failed | {"failed_documents": [told]}, 1)
    said = await eu.email()
    assert ("was not delivered by the portal" in said) is portal
    assert ("could not be collected" in said) is not portal


AGAIN = "We ask for it again."
PUBLICATION = ("stcrt-2026-46054", "stcrt-2026-46054", "nl", "2026-12-01")
VERSION = (f"{ID}.en", LAW, "en", "2026-11-01")


def _since(ago: float) -> dict[str, Any]:
    """A run that started `ago` hours before the email read from two days before the last one."""
    return {"since": (AT - (ago + 72) * HOUR).isoformat()}


async def _downloads_fail(
    portal: Portal, row: tuple[str, str, str, str], ago: float, **more: Any
) -> None:
    await portal.ran(ago, _since(ago) | failures(row, stage="fetch") | more, 1)


async def test_a_document_that_we_have_and_could_not_get_again(eu: Portal) -> None:
    """Each run lists two days of the one before too. A download that fails then says nothing about
    a newer version, and the look-back leaves a document that we have alone."""
    await eu.ran(28.5, _since(28.5))
    await eu.have(LAW, (VERSION[0], "en", date(2026, 11, 1)), ago=28.5)
    await _downloads_fail(eu, VERSION, 4.5, look_back={"since": "2026-12-15"})
    said = await eu.email()
    which = "the version of 1 November 2026 in English"
    assert "1 document may have changed" in said and AGAIN not in said
    assert f"{NAME}: {which} could not be downloaded again; it may have changed.\n" in said
    async with eu.sessions.begin() as session:
        await session.execute(update(Expression).values(retrieved_at=AT - 2 * HOUR))
    said = await eu.email()
    assert "[Resolved]" in said and f"{NAME}: {which} was downloaded again.\n" in said
    assert "newer" not in said and "now" not in said


async def test_a_publication_that_we_have_and_could_not_get_again(dutch: Portal) -> None:
    await dutch.have(PUBLICATION[0], (PUBLICATION[0], "nl", date(2026, 12, 1)))
    await _downloads_fail(dutch, PUBLICATION, 4.5)
    said = await dutch.email()
    assert "1 document may have changed" in said
    assert "European Parliament: could not be downloaded again; it may have changed.\n" in said


async def test_a_law_that_failed_as_a_whole_is_one_that_we_have(
    sessions: Sessions, source: RegisteredSource
) -> None:
    """A run can name the law and no version of it."""
    laws = await Portal(sessions, source, "nl_bwb").add()
    await laws.have("BWBR0030197", ("BWBR0030197_2026-11-01_0", "nl", date(2026, 11, 1)))
    failed = {"native_id": "BWBR0030197", "stage": "fetch", "reason": ""}
    await laws.ran(4.5, {"failed_documents": [failed]}, 1)
    said = await laws.email()
    assert "1 document may have changed" in said
    assert "(BWBR0030197): could not be downloaded again; it may have changed.\n" in said


async def test_a_language_that_we_never_had_is_missing(eu: Portal) -> None:
    await eu.have(LAW, (VERSION[0], "en", date(2026, 11, 1)))
    await eu.ran(4.5, in_languages(["en", "de"], "2026-11-01"), 2)
    said = await eu.email()
    assert "1 document missing" in said and "may have changed" not in said
    assert "the version of 1 November 2026 in 2 languages could not be read.\n" in said


async def test_the_next_run_asks_again_for_what_failed_in_the_last_one(dutch: Portal) -> None:
    """It starts two days before the last one did. After a day more that is not certain."""
    await _downloads_fail(dutch, PUBLICATION, 28.5)
    assert f"could not be collected. {AGAIN}\n" in await dutch.email()
    await dutch.ran(4.5, _since(4.5))
    assert AGAIN not in await dutch.email()
    await _downloads_fail(dutch, PUBLICATION, 4.4)
    assert AGAIN not in await dutch.email()


@pytest.mark.parametrize(
    "more",
    [
        {"short": {"why": "missing"}},
        {"route": "another"},
        {"starts_late": True},
        {"since": None},
        {"since": (AT - 4 * 72 * HOUR).isoformat()},
    ],
    ids=["short", "another route", "late", "no start", "days were skipped before it"],
)
async def test_of_a_run_that_is_not_like_others_nothing_follows(
    dutch: Portal, more: dict[str, Any]
) -> None:
    await _downloads_fail(dutch, PUBLICATION, 4.5, **more)
    said = await dutch.email()
    assert "could not be collected.\n" in said and AGAIN not in said


@pytest.mark.parametrize("stage", ["host_not_allowed", "x"])
async def test_what_no_run_asks_the_portal_for_is_not_asked_again(
    dutch: Portal, stage: str
) -> None:
    await dutch.ran(4.5, _since(4.5) | failures(PUBLICATION, stage=stage), 1)
    assert AGAIN not in await dutch.email()


async def test_a_source_that_is_switched_off_asks_for_nothing(dutch: Portal) -> None:
    await _downloads_fail(dutch, PUBLICATION, 4.5)
    config = dutch.source.config.model_copy(update={"enabled": False})
    dutch.source = replace(dutch.source, config=config)
    assert AGAIN not in await dutch.email()


WHOLE: dict[str, Any] = {
    "since": "2026-12-15",
    "works": 1,
    "skipped": {},
    "found": 1,
    "texts_again": 0,
    "collected": 1,
    "failed": 0,
    "failures": {},
    "refused_before": 0,
    "other_work": 0,
    "other_work_documents": [],
    "documents_waiting": 0,
    "works_waiting": 0,
    "fetch_outcomes": {"ok": 2},
    "failed_documents": [],
    "failed_snapshots": [],
    "failed_expressions": [],
    "failed_versions": [],
}
"""What a run writes of a complete look-back, as `tests/runs/test_look_back.py` compares it. One
that ended early has an `error` too."""


@pytest.mark.parametrize(
    ("days", "back", "again"),
    [
        (8, WHOLE, True),
        (20, WHOLE, False),
        (8, WHOLE | {"error": "10 downloads in a row failed"}, False),
        (8, WHOLE | {"documents_waiting": 3}, False),
        (8, WHOLE | {"works_waiting": 3}, False),
        (8, WHOLE | {"other_work": 1, "other_work_documents": [VERSION[0]]}, False),
        (8, WHOLE | {"other_work": 1, "other_work_documents": ["another"]}, True),
        (8, WHOLE | {"other_work": 51, "other_work_documents": ["another"] * 50}, False),
        (8, None, False),
    ],
)
async def test_the_look_back_asks_again_for_what_it_reads(
    eu: Portal, days: int, back: dict[str, Any] | None, again: bool
) -> None:
    assert back is None or back.keys() <= WHOLE.keys() | {"error"}
    await _downloads_fail(eu, VERSION, days * 24)
    await eu.ran(4.5, _since(4.5) | ({} if back is None else {"look_back": back}))
    assert (AGAIN in await eu.email()) is again


@pytest.mark.parametrize(
    ("since", "again"),
    [("2026-12-15T23:59:00+00:00", False), ("2026-12-16T00:00:00+00:00", True)],
)
async def test_the_first_day_of_the_next_look_back(eu: Portal, since: str, again: bool) -> None:
    """The email is of 29 December, so the next run reads from the 16th."""
    await _downloads_fail(eu, VERSION, 200, since=since)
    await eu.ran(4.5, _since(4.5) | {"look_back": WHOLE})
    assert (AGAIN in await eu.email()) is again


async def test_what_failed_in_the_look_back_changed_on_a_day_that_is_not_known(
    eu: Portal,
) -> None:
    back = WHOLE | failures(VERSION, stage="fetch") | {"failed": 1}
    await eu.ran(4.5, _since(4.5) | {"look_back": back})
    said = await eu.email()
    assert "could not be collected.\n" in said and AGAIN not in said


@pytest.mark.parametrize("published", [True, False])
async def test_what_was_refused_is_not_asked_for_again(eu: Portal, published: bool) -> None:
    """Also by a run that was not published: the look-back reads the rows of all."""
    more = {} if published else {"verdict": RunVerdict.QUARANTINED}
    await eu.ran(100.5, _since(100.5) | failures(VERSION), 1, **more)
    await _downloads_fail(eu, VERSION, 76.5)
    await eu.ran(4.5, _since(4.5) | {"look_back": WHOLE})
    said = await eu.email()
    assert "could not be collected.\n" in said and AGAIN not in said


async def test_refused_yesterday_and_not_delivered_today(eu: Portal) -> None:
    await eu.ran(28.5, _since(28.5) | failures(VERSION), 1)
    await _downloads_fail(eu, VERSION, 4.5, look_back=WHOLE)
    said = await eu.email()
    assert "could not be collected.\n" in said and AGAIN not in said


async def test_what_is_withdrawn_is_not_asked_for_again(eu: Portal) -> None:
    law = await eu.have(LAW, ("h.en", "en", date(2020, 1, 1)))
    await _downloads_fail(eu, VERSION, 4.5, look_back=WHOLE)
    assert AGAIN in await eu.email()
    async with eu.sessions.begin() as session:
        session.add(Tombstone(work_id=law, reason=TombstoneReason.SOURCE_WITHDRAWN))
    assert AGAIN not in await eu.email()


async def test_nothing_is_promised_when_only_some_are_asked_for(eu: Portal) -> None:
    await _downloads_fail(eu, VERSION, 20 * 24)
    await _downloads_fail(eu, (f"{ID}.nl", LAW, "nl", "2026-11-01"), 4.5, look_back=WHOLE)
    said = await eu.email()
    assert "in 2 languages could not be collected.\n" in said and "again" not in said

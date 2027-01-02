"""lawc.db.repository: what each read path returns for live data."""

from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.db.models import (
    ChangeEvent,
    ChangeKind,
    Expression,
    IdentifierAlias,
    ProvisionVersion,
    Run,
    RunVerdict,
    Source,
    UnappliedEffect,
    Work,
)
from lawc.db.repository import ProvisionText, Repository

MakeWork = Callable[..., Awaitable[Work]]
MakeExpression = Callable[..., Awaitable[Expression]]
AddProvisions = Callable[..., Awaitable[list[ProvisionVersion]]]


@pytest.fixture
def repo(session: AsyncSession) -> Repository:
    return Repository(session)


# --- works ------------------------------------------------------------------------ #


async def test_get_work(repo: Repository, make_work: MakeWork) -> None:
    work = await make_work(native_id="BWBR0001886")
    assert await repo.get_work(work.id) == work
    assert await repo.get_work(work.id + 1000) is None


async def test_resolve_by_native_id_or_any_alias(repo: Repository, make_work: MakeWork) -> None:
    gdpr = await make_work(
        native_id="3e485e15-11bd-11e6-ba9a-01aa75ed71a1",
        jurisdiction="EU",
        aliases={"celex": "32016R0679", "eli": "http://data.europa.eu/eli/reg/2016/679/oj"},
    )
    await make_work(native_id="other")
    assert await repo.resolve("3e485e15-11bd-11e6-ba9a-01aa75ed71a1") == [gdpr]
    assert await repo.resolve("32016R0679") == [gdpr]
    assert await repo.resolve("32016R0679", scheme="celex") == [gdpr]
    assert await repo.resolve("32016R0679", scheme="eli") == []
    assert await repo.resolve("http://data.europa.eu/eli/reg/2016/679/oj") == [gdpr]
    assert await repo.resolve("32016r0679") == []  # exact match only
    assert await repo.resolve("nothing") == []


async def test_resolve_returns_every_work_a_bare_value_names(
    session: AsyncSession, repo: Repository, make_work: MakeWork
) -> None:
    one = await make_work(native_id="one", aliases={"celex": "X1"})
    two = await make_work(native_id="two", aliases={"oj": "X1"})
    # A work whose native id equals another work's alias.
    three = await make_work(native_id="X1")
    # A work named twice by the same value is listed once.
    session.add(IdentifierAlias(work_id=three.id, scheme="bwb", value="X1"))
    await session.flush()
    assert await repo.resolve("X1") == [one, two, three]


async def test_list_works_filters_and_pages_by_id(repo: Repository, make_work: MakeWork) -> None:
    nl_act = await make_work(native_id="a", jurisdiction="NL", type="act")
    eu_act = await make_work(native_id="b", jurisdiction="EU", type="act")
    nl_gazette = await make_work(native_id="c", jurisdiction="NL", type="gazette")
    assert await repo.list_works() == [nl_act, eu_act, nl_gazette]
    assert await repo.list_works(jurisdiction="NL") == [nl_act, nl_gazette]
    assert await repo.list_works(work_type="act") == [nl_act, eu_act]
    assert await repo.list_works(jurisdiction="NL", work_type="gazette") == [nl_gazette]
    assert await repo.list_works(limit=2) == [nl_act, eu_act]
    assert await repo.list_works(after_id=eu_act.id) == [nl_gazette]


# --- expressions ------------------------------------------------------------------- #


async def test_expressions_of_orders_by_language_then_validity(
    repo: Repository, make_work: MakeWork, make_expression: MakeExpression
) -> None:
    work = await make_work(native_id="w")
    nl_2025 = await make_expression(work=work, language="nl", valid_from=date(2025, 1, 1))
    en_2020 = await make_expression(work=work, language="en", valid_from=date(2020, 1, 1))
    nl_2020 = await make_expression(work=work, language="nl", valid_from=date(2020, 1, 1))
    assert await repo.expressions_of(work.id) == [en_2020, nl_2020, nl_2025]
    assert await repo.expressions_of(work.id, language="nl") == [nl_2020, nl_2025]
    assert await repo.get_expression(nl_2025.id) == nl_2025
    assert await repo.get_expression(nl_2025.id + 1000) is None


async def test_expressions_keep_their_provenance(
    repo: Repository, make_work: MakeWork, make_expression: MakeExpression
) -> None:
    work = await make_work(native_id="cellar:oj", jurisdiction="EU")
    expression = await make_expression(
        work=work,
        language="en",
        valid_from=date(2026, 12, 11),
        published_on=date(2026, 12, 11),
        gazette_ref="OJ L, 2026/2412",
        authentic_url="https://example.test/oj.pdf",
        schema_version="formex-4.0",
        title="Commission Regulation",
    )
    stored = await repo.get_expression(expression.id)
    assert stored is not None
    assert stored.raw_sha256 == expression.raw_sha256
    assert (stored.published_on, stored.gazette_ref) == (date(2026, 12, 11), "OJ L, 2026/2412")
    assert stored.authoritative is False
    assert stored.source_declared is True
    assert stored.source_metadata == {}


# --- provisions -------------------------------------------------------------------- #


async def test_provisions_of_an_expression_in_document_order(
    session: AsyncSession,
    repo: Repository,
    make_work: MakeWork,
    make_expression: MakeExpression,
    add_provisions: AddProvisions,
) -> None:
    work = await make_work(native_id="w")
    expression = await make_expression(work=work, valid_from=date(2026, 1, 1))
    [art1, art2] = await add_provisions(
        expression=expression, provisions=[("art1", "Eerste."), ("art2", "Tweede.")]
    )
    await session.execute(
        update(ProvisionVersion).where(ProvisionVersion.id == art2.id).values(heading="Kop")
    )
    rows = await repo.provisions_of(expression.id)
    assert rows == [
        ProvisionText(
            expression_id=expression.id,
            provision_id=art1.provision_id,
            provision_version_id=art1.id,
            path="art1",
            ordinal=0,
            language="nl",
            number="1",
            heading=None,
            text="Eerste.",
            text_sha256=art1.text_sha256,
        ),
        ProvisionText(
            expression_id=expression.id,
            provision_id=art2.provision_id,
            provision_version_id=art2.id,
            path="art2",
            ordinal=1,
            language="nl",
            number="2",
            heading="Kop",
            text="Tweede.",
            text_sha256=art2.text_sha256,
        ),
    ]


async def test_provision_versions_list_each_distinct_text_once_in_validity_order(
    session: AsyncSession,
    repo: Repository,
    make_work: MakeWork,
    make_expression: MakeExpression,
    add_provisions: AddProvisions,
) -> None:
    work = await make_work(native_id="w")
    texts = ["Tekst A.", "Tekst A.", "Tekst B."]
    starts = [date(2018, 1, 1), date(2020, 1, 1), date(2022, 1, 1)]
    versions = []
    # Ingested newest first, as a backfill would: order must come from validity.
    for start, body in reversed(list(zip(starts, texts, strict=True))):
        expression = await make_expression(work=work, valid_from=start)
        versions += await add_provisions(expression=expression, provisions=[("art1", body)])
    english = await make_expression(work=work, language="en", valid_from=date(2018, 1, 1))
    [english_version] = await add_provisions(expression=english, provisions=[("art1", "Text A.")])

    tekst_b, tekst_a, _ = versions
    history = await repo.provision_versions(work.id, "art1", language="nl")
    assert history == [tekst_a, tekst_b]
    assert await repo.provision_versions(work.id, "art1") == [english_version, tekst_a, tekst_b]
    assert await repo.provision_versions(work.id, "art9") == []


# --- change feed ------------------------------------------------------------------- #


async def test_changes_after_pages_by_cursor_and_filters(
    session: AsyncSession, source: Source, repo: Repository, make_work: MakeWork
) -> None:
    run = Run(source_id=source.id, verdict=RunVerdict.PUBLISHABLE)
    session.add(run)
    nl = await make_work(native_id="nl", jurisdiction="NL", type="act")
    eu = await make_work(native_id="eu", jurisdiction="EU", type="act")
    gazette = await make_work(native_id="gz", jurisdiction="NL", type="gazette")
    events = [
        ChangeEvent(kind=ChangeKind.ADDED, work_id=work.id, run_id=run.id)
        for work in (nl, eu, gazette, nl)
    ]
    session.add_all(events)
    await session.flush()
    ids = [event.id for event in events]

    assert [e.id for e in await repo.changes_after(0)] == ids
    assert [e.id for e in await repo.changes_after(ids[1])] == ids[2:]
    assert [e.id for e in await repo.changes_after(0, limit=2)] == ids[:2]
    assert [e.id for e in await repo.changes_after(0, work_id=nl.id)] == [ids[0], ids[3]]
    assert [e.id for e in await repo.changes_after(0, jurisdiction="NL")] == [
        ids[0],
        ids[2],
        ids[3],
    ]
    assert [e.id for e in await repo.changes_after(0, work_type="gazette")] == [ids[2]]
    assert await repo.changes_after(ids[-1]) == []
    assert events[0].recorded_at <= datetime.now(UTC)


async def test_unapplied_effects_of_a_work(
    session: AsyncSession, repo: Repository, make_work: MakeWork, source: Source
) -> None:
    """Those of one language, the newest first."""
    work = await make_work(native_id="w")
    run = Run(source_id=source.id)
    session.add(run)
    await session.flush()
    assert await repo.unapplied_effects_of(work.id, "en") == []
    day = datetime(2027, 1, 1, tzinfo=UTC)

    async def effect(ref: str, language: str = "en", **fields: Any) -> UnappliedEffect:
        row = UnappliedEffect(
            work_id=work.id,
            language=language,
            source_ref=ref,
            affecting_ref="ukpga/2026/7",
            run_id=run.id,
            **{"observed_at": day, **fields},
        )
        session.add(row)
        await session.flush()
        return row

    old = await effect("old", observed_at=day - timedelta(days=1), in_force_on=date(2029, 1, 1))
    undated = await effect("undated")
    early = await effect("early", in_force_on=date(2027, 4, 1))
    late = await effect("late", in_force_on=date(2027, 7, 1))
    also_late = await effect("also late", in_force_on=date(2027, 7, 1))
    dutch = await effect("old", language="nl")
    newest_first = [also_late, late, early, undated, old]
    assert await repo.unapplied_effects_of(work.id, "en") == newest_first
    # Also when Postgres does not read them from the index, which has this order.
    await session.execute(text("SET LOCAL enable_indexscan = off"))
    assert await repo.unapplied_effects_of(work.id, "en") == newest_first
    assert await repo.unapplied_effects_of(work.id, "nl") == [dutch]

"""Constraints the schema enforces itself, whatever code writes to it."""

from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime
from hashlib import sha256

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.db.models import (
    Expression,
    ExpressionProvision,
    IdentifierAlias,
    Provision,
    ProvisionVersion,
    RawSnapshot,
    Run,
    RunStatus,
    RunVerdict,
    Source,
    Tombstone,
    TombstoneReason,
    Work,
)

MakeWork = Callable[..., Awaitable[Work]]
MakeExpression = Callable[..., Awaitable[Expression]]
AddProvisions = Callable[..., Awaitable[list[ProvisionVersion]]]


def _hash(text: str) -> str:
    return sha256(text.encode()).hexdigest()


async def _rejected(session: AsyncSession, *rows: object) -> None:
    """Assert that flushing `rows` fails with an integrity error, keeping the session usable."""
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            session.add_all(rows)
            await session.flush()


# --- identifiers (F23) ---------------------------------------------------------- #


@pytest.mark.parametrize(
    ("scheme", "value"),
    [
        ("celex", "C/2026/06423"),
        ("celex", "52026AS122461"),
        ("celex", "32026D06441"),
        ("eli", "http://data.europa.eu/eli/reg/2016/679/oj"),
        ("juriconnect", "jci1.3:c:BWBR0001886&artikel=1"),
    ],
)
async def test_any_identifier_shape_is_accepted(
    session: AsyncSession, make_work: MakeWork, scheme: str, value: str
) -> None:
    work = await make_work(native_id="w", aliases={scheme: value})
    stored = await session.scalar(
        select(IdentifierAlias.value).where(IdentifierAlias.work_id == work.id)
    )
    assert stored == value


async def test_an_alias_names_one_work_per_scheme(
    session: AsyncSession, make_work: MakeWork
) -> None:
    first = await make_work(native_id="first", aliases={"celex": "32016R0679"})
    second = await make_work(native_id="second")
    await _rejected(session, IdentifierAlias(work_id=second.id, scheme="celex", value="32016R0679"))
    # The same value under another scheme is a different identifier.
    session.add(IdentifierAlias(work_id=second.id, scheme="oj", value="32016R0679"))
    await session.flush()
    assert first.id != second.id


async def test_a_native_id_is_unique_per_source(session: AsyncSession, make_work: MakeWork) -> None:
    work = await make_work(native_id="BWBR0001886")
    await _rejected(
        session,
        Work(source_id=work.source_id, jurisdiction="NL", native_id="BWBR0001886", type="x"),
    )


async def test_empty_identifiers_are_refused(session: AsyncSession, make_work: MakeWork) -> None:
    work = await make_work(native_id="w")
    await _rejected(session, IdentifierAlias(work_id=work.id, scheme="celex", value=""))
    await _rejected(session, IdentifierAlias(work_id=work.id, scheme="", value="x"))


# --- expressions ------------------------------------------------------------------ #


async def test_validity_must_end_after_it_starts(
    session: AsyncSession, make_work: MakeWork, make_expression: MakeExpression
) -> None:
    work = await make_work(native_id="w")
    expression = await make_expression(work=work, valid_from=date(2026, 1, 1))
    for valid_to in (date(2026, 1, 1), date(2025, 12, 31)):
        with pytest.raises(IntegrityError):
            async with session.begin_nested():
                await session.execute(
                    update(Expression)
                    .where(Expression.id == expression.id)
                    .values(valid_to=valid_to)
                )


async def test_efficacy_must_end_after_it_starts(
    session: AsyncSession, make_work: MakeWork, make_expression: MakeExpression
) -> None:
    work = await make_work(native_id="w")
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            await make_expression(
                work=work,
                valid_from=date(2026, 1, 1),
                efficacy_from=date(2027, 1, 1),
                efficacy_to=date(2027, 1, 1),
            )
    # Without a declared start, efficacy starts with validity.
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            await make_expression(
                work=work, valid_from=date(2026, 1, 1), efficacy_to=date(2025, 6, 1)
            )


@pytest.mark.parametrize("language", ["NL", "dutch", "n", ""])
async def test_language_is_a_lowercase_iso_639_code(
    session: AsyncSession, make_work: MakeWork, make_expression: MakeExpression, language: str
) -> None:
    work = await make_work(native_id="w")
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            await make_expression(work=work, valid_from=date(2026, 1, 1), language=language)


async def test_a_source_version_id_is_one_expression_per_language(
    session: AsyncSession, make_work: MakeWork, make_expression: MakeExpression
) -> None:
    work = await make_work(native_id="w")
    await make_expression(work=work, valid_from=date(2026, 1, 1), native_id="2026-01-01_0")
    await make_expression(
        work=work, valid_from=date(2026, 1, 1), native_id="2026-01-01_0", language="en"
    )
    # Expressions without a source version id never collide.
    await make_expression(work=work, valid_from=date(2026, 1, 1))
    await make_expression(work=work, valid_from=date(2026, 1, 1))
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            await make_expression(work=work, valid_from=date(2026, 2, 1), native_id="2026-01-01_0")


async def test_an_expression_needs_its_raw_snapshot(
    session: AsyncSession, make_work: MakeWork, make_expression: MakeExpression
) -> None:
    work = await make_work(native_id="w")
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            await make_expression(work=work, valid_from=date(2026, 1, 1), raw_sha256="0" * 64)


async def test_raw_snapshot_hash_is_lowercase_hex(session: AsyncSession) -> None:
    await _rejected(session, RawSnapshot(sha256="ABC", blob_key="sha256/x", size_bytes=1))


# --- provisions ------------------------------------------------------------------ #


async def test_provision_versions_are_deduplicated_by_hash(
    session: AsyncSession, make_work: MakeWork
) -> None:
    work = await make_work(native_id="w")
    provision = Provision(work_id=work.id, path="art1")
    session.add(provision)
    await session.flush()
    digest = _hash("Artikel 1")
    session.add(
        ProvisionVersion(provision_id=provision.id, language="nl", text_sha256=digest, text="x")
    )
    await session.flush()
    await _rejected(
        session,
        ProvisionVersion(provision_id=provision.id, language="nl", text_sha256=digest, text="x"),
    )
    # The same hash in another language is another version (numbers-only annexes).
    session.add(
        ProvisionVersion(provision_id=provision.id, language="en", text_sha256=digest, text="x")
    )
    await session.flush()
    await _rejected(
        session,
        ProvisionVersion(provision_id=provision.id, language="nl", text_sha256="nothex", text="y"),
    )


async def test_a_version_is_not_its_own_predecessor(
    session: AsyncSession,
    make_work: MakeWork,
    make_expression: MakeExpression,
    add_provisions: AddProvisions,
) -> None:
    work = await make_work(native_id="w")
    expression = await make_expression(work=work, valid_from=date(2026, 1, 1))
    [version] = await add_provisions(expression=expression, provisions=[("art1", "text")])
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            await session.execute(
                update(ProvisionVersion)
                .where(ProvisionVersion.id == version.id)
                .values(predecessor_id=version.id)
            )


async def test_an_expression_holds_text_in_its_own_language_only(
    session: AsyncSession,
    make_work: MakeWork,
    make_expression: MakeExpression,
    add_provisions: AddProvisions,
) -> None:
    work = await make_work(native_id="w")
    dutch = await make_expression(work=work, valid_from=date(2026, 1, 1), language="nl")
    english = await make_expression(work=work, valid_from=date(2026, 1, 1), language="en")
    [dutch_text] = await add_provisions(expression=dutch, provisions=[("art1", "Artikel 1")])
    for language in ("en", "nl"):
        # Whichever language the row claims, one of the two composite keys fails.
        await _rejected(
            session,
            ExpressionProvision(
                expression_id=english.id,
                provision_id=dutch_text.provision_id,
                provision_version_id=dutch_text.id,
                work_id=work.id,
                language=language,
                ordinal=0,
            ),
        )


async def test_an_expression_holds_provisions_of_its_own_work_only(
    session: AsyncSession,
    make_work: MakeWork,
    make_expression: MakeExpression,
    add_provisions: AddProvisions,
) -> None:
    one = await make_work(native_id="one")
    other = await make_work(native_id="other")
    first = await make_expression(work=one, valid_from=date(2026, 1, 1))
    second = await make_expression(work=other, valid_from=date(2026, 1, 1))
    [version] = await add_provisions(expression=first, provisions=[("art1", "text")])
    await _rejected(
        session,
        ExpressionProvision(
            expression_id=second.id,
            provision_id=version.provision_id,
            provision_version_id=version.id,
            work_id=other.id,
            language="nl",
            ordinal=0,
        ),
    )


async def test_ordinals_are_unique_per_expression_at_commit(
    session: AsyncSession,
    make_work: MakeWork,
    make_expression: MakeExpression,
    add_provisions: AddProvisions,
) -> None:
    work = await make_work(native_id="w")
    expression = await make_expression(work=work, valid_from=date(2026, 1, 1))
    versions = await add_provisions(expression=expression, provisions=[("a", "1"), ("b", "2")])
    # Deferred: two rows may swap places inside one transaction.
    async with session.begin_nested():
        for version, ordinal in zip(versions, (1, 0), strict=True):
            await session.execute(
                update(ExpressionProvision)
                .where(ExpressionProvision.provision_version_id == version.id)
                .values(ordinal=ordinal)
            )
    # Checked at commit; these tests never commit, so ask for the check now.
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            await session.execute(
                update(ExpressionProvision)
                .where(ExpressionProvision.expression_id == expression.id)
                .values(ordinal=5)
            )
            await session.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))


# --- tombstones and runs ------------------------------------------------------------ #


async def test_a_tombstone_names_exactly_one_work_or_expression(
    session: AsyncSession, make_work: MakeWork, make_expression: MakeExpression
) -> None:
    work = await make_work(native_id="w")
    expression = await make_expression(work=work, valid_from=date(2026, 1, 1))
    reason = TombstoneReason.SOURCE_WITHDRAWN
    await _rejected(session, Tombstone(reason=reason))
    await _rejected(session, Tombstone(work_id=work.id, expression_id=expression.id, reason=reason))
    session.add(Tombstone(work_id=work.id, reason=reason))
    await session.flush()
    await _rejected(session, Tombstone(work_id=work.id, reason=TombstoneReason.TAKEDOWN))


async def test_run_status_and_finish_time_agree(session: AsyncSession, source: Source) -> None:
    finished = datetime.now(UTC)
    await _rejected(session, Run(source_id=source.id, status=RunStatus.SUCCEEDED))
    await _rejected(
        session, Run(source_id=source.id, status=RunStatus.RUNNING, finished_at=finished)
    )
    run = Run(source_id=source.id, status=RunStatus.SUCCEEDED, finished_at=finished)
    session.add(run)
    await session.flush()


async def test_run_verdicts_round_trip_as_enums(session: AsyncSession, source: Source) -> None:
    run = Run(source_id=source.id, verdict=RunVerdict.HELD, verdict_reason="42% changed")
    session.add(run)
    await session.flush()
    run_id = run.id
    session.expire(run)
    stored = await session.scalar(select(Run).where(Run.id == run_id))
    assert stored is not None
    assert stored.verdict is RunVerdict.HELD
    assert stored.status is RunStatus.RUNNING
    assert stored.schema_versions == {}
    assert stored.discovered_count == 0


async def test_unknown_verdicts_are_refused(session: AsyncSession, source: Source) -> None:
    run = Run(source_id=source.id)
    session.add(run)
    await session.flush()
    # Raw SQL, so the database's check is what refuses it (the ORM type would too).
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            await session.execute(
                text("UPDATE run SET verdict = 'probably_fine' WHERE id = :id"), {"id": run.id}
            )

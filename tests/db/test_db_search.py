"""Full-text search: a text-search configuration per row (F21)."""

from collections.abc import Awaitable, Callable
from hashlib import sha256

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.db.models import Provision, ProvisionVersion, Work
from lawc.db.search import SEARCH_CONFIGS, search_config_for

MakeWork = Callable[..., Awaitable[Work]]

# The 24 official EU languages (ISO 639-1).
EU_LANGUAGES = (
    *("bg", "cs", "da", "de", "el", "en", "es", "et", "fi", "fr", "ga", "hr"),
    *("hu", "it", "lt", "lv", "mt", "nl", "pl", "pt", "ro", "sk", "sl", "sv"),
)


@pytest.mark.parametrize(
    ("language", "config"),
    [("nl", "dutch"), ("en", "english"), ("de", "german"), ("fr", "french"), ("NL", "dutch")],
)
def test_m1_full_text_languages_have_a_stemmer(language: str, config: str) -> None:
    assert search_config_for(language) == config


@pytest.mark.parametrize("language", ["bg", "hr", "cs", "lv", "mt", "sk", "sl", "xx"])
def test_languages_without_a_stemmer_fall_back_to_simple(language: str) -> None:
    assert search_config_for(language) == "simple"


async def test_every_mapped_configuration_exists_in_postgres(session: AsyncSession) -> None:
    installed = set((await session.scalars(text("SELECT cfgname FROM pg_ts_config"))).all())
    assert set(SEARCH_CONFIGS.values()) <= installed
    assert {search_config_for(language) for language in EU_LANGUAGES} <= installed


async def _version(session: AsyncSession, work: Work, language: str, body: str) -> int:
    provision = Provision(work_id=work.id, path=f"art-{language}")
    session.add(provision)
    await session.flush()
    version = ProvisionVersion(
        provision_id=provision.id,
        language=language,
        text_sha256=sha256(body.encode()).hexdigest(),
        text=body,
    )
    session.add(version)
    await session.flush()
    return version.id


async def test_search_config_follows_the_language(
    session: AsyncSession, make_work: MakeWork
) -> None:
    work = await make_work(native_id="BWBR0005290")
    dutch = await _version(session, work, "nl", "De huurovereenkomsten worden schriftelijk.")
    bulgarian = await _version(session, work, "bg", "Договорите за наем")
    rows = await session.execute(
        select(ProvisionVersion.id, ProvisionVersion.search_config).where(
            ProvisionVersion.id.in_([dutch, bulgarian])
        )
    )
    configs = {version_id: config for version_id, config in rows}
    assert configs == {dutch: "dutch", bulgarian: "simple"}


async def test_dutch_search_matches_through_stemming(
    session: AsyncSession, make_work: MakeWork
) -> None:
    work = await make_work(native_id="BWBR0005290")
    version_id = await _version(
        session, work, "nl", "De huurovereenkomsten worden schriftelijk aangegaan."
    )
    query = func.to_tsquery(text("'dutch'::regconfig"), "huurovereenkomst")
    matched = await session.scalars(
        select(ProvisionVersion.id).where(ProvisionVersion.text_search.op("@@")(query))
    )
    assert matched.all() == [version_id]

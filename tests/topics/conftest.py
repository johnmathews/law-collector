"""Fixtures of the topics' tests: W3's Postgres fixtures, documents in it, and a scripted Jev."""

import importlib.util
import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from hashlib import sha256
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx2
import pytest
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from lawc.db.models import (
    ChangeEvent,
    ChangeKind,
    Expression,
    ExpressionProvision,
    Provision,
    ProvisionVersion,
    RawSnapshot,
    Source,
    Work,
)
from lawc.topics import work
from lawc.topics.jev import JevClient
from lawc.topics.model import TOPIC_IDS, TOPICS

Sessions = async_sessionmaker[AsyncSession]
STARTED = date(2020, 1, 1)


def _load_db_conftest() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "lawc_tests_db_fixtures", Path(__file__).resolve().parents[1] / "db" / "conftest.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_db = _load_db_conftest()
postgres_available = _db.postgres_available
template_database = _db.template_database
fresh_database_url = _db.fresh_database_url


@pytest.fixture
async def sessions(fresh_database_url: str) -> AsyncIterator[Sessions]:
    # With a pool, as the worker has. One connection a session would be 3,000 in these tests,
    # which is more than Docker on a Mac forwards without dropping some.
    engine = create_async_engine(fresh_database_url, pool_size=10)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@dataclass
class Jev:
    """Stands in for the service. It reads the topics off the title: "customs transport" is about
    customs first, and transport too. `trouble` answers with another status for a title, or breaks
    the line with an exception."""

    asked: list[dict[str, str]] = field(default_factory=list)
    trouble: dict[str, int | Exception] = field(default_factory=dict)
    tokens: int = 4000
    model: str = "jev-1.16.0"
    during: Callable[[], Any] | None = None

    async def __call__(self, request: httpx2.Request) -> httpx2.Response:
        state = json.loads(request.content)["state"]
        self.asked.append(state)
        if self.during is not None:
            await self.during()
        trouble = self.trouble.get(state["title"])
        if isinstance(trouble, Exception):
            raise trouble
        if trouble is not None:
            return httpx2.Response(trouble)
        names = {topic.id: topic.en for topic in TOPICS}
        topics = [word for word in state["title"].split() if word in names]
        answers: dict[str, Any] = {t: {"noul": 0.95 if t in topics else 0.0} for t in TOPIC_IDS}
        main = names[topics[0]] if topics else "None of these"
        answers["main"] = {
            "choice": main,
            "probabilities": dict.fromkeys(names.values(), 0.0) | {main: 1.0},
        }
        body = {
            "model": self.model,
            "answers": answers,
            "usage": {"input_tokens": self.tokens},
        }
        return httpx2.Response(200, json=body)

    def client(self, key: SecretStr = SecretStr("ts_not_a_real_key")) -> JevClient:  # noqa: B008
        async def no_wait(seconds: float) -> None:
            return None

        return JevClient(key, transport=httpx2.MockTransport(self), sleep=no_wait)


@pytest.fixture
def jev() -> Jev:
    return Jev()


@dataclass
class Library:
    """Writes documents as a published run leaves them."""

    sessions: Sessions

    async def add(
        self,
        native_id: str,
        title: str,
        text: str = "Article 1",
        *,
        source: str = "one",
        language: str = "nl",
        valid_from: date = STARTED,
        event: bool = True,
    ) -> int:
        """Add a version, with its work and source when they are new. Returns the work's id."""
        async with self.sessions.begin() as session:
            src = await session.scalar(select(Source).where(Source.key == source))
            if src is None:
                src = Source(key=source, name=source, jurisdiction="NL")
                session.add(src)
            raw = await session.get(RawSnapshot, "0" * 64)
            if raw is None:
                session.add(
                    RawSnapshot(sha256="0" * 64, blob_key="x", size_bytes=1, media_type="text/xml")
                )
            await session.flush()
            work = await session.scalar(
                select(Work).where(Work.source_id == src.id, Work.native_id == native_id)
            )
            if work is None:
                work = Work(source_id=src.id, jurisdiction="NL", native_id=native_id, type="act")
                session.add(work)
                await session.flush()
            version = Expression(
                work_id=work.id,
                native_id=f"{native_id}-{language}-{valid_from}-{title}",
                language=language,
                title=title,
                valid_from=valid_from,
                source_declared=True,
                authoritative=False,
                source_url="https://example.test/doc.xml",
                retrieved_at=datetime(2026, 12, 14, tzinfo=UTC),
                raw_sha256="0" * 64,
                source_format="test-xml",
            )
            session.add(version)
            await session.flush()
            for ordinal, piece in enumerate(text.split("\n")):
                path = f"{version.id}/{ordinal}"
                provision = Provision(work_id=work.id, path=path)
                session.add(provision)
                await session.flush()
                words = ProvisionVersion(
                    provision_id=provision.id,
                    language=language,
                    text_sha256=sha256(piece.encode()).hexdigest(),
                    text=piece,
                )
                session.add(words)
                await session.flush()
                session.add(
                    ExpressionProvision(
                        expression_id=version.id,
                        provision_id=provision.id,
                        provision_version_id=words.id,
                        work_id=work.id,
                        language=language,
                        ordinal=ordinal,
                    )
                )
            if event:
                session.add(ChangeEvent(kind=ChangeKind.WITHDRAWN, work_id=work.id))
            return work.id

    async def correct(self, work_id: int, title: str, *, event: bool = True) -> None:
        """Change the title in place, as a correction does, and tell the feed."""
        async with self.sessions.begin() as session:
            for version in await session.scalars(
                select(Expression).where(Expression.work_id == work_id)
            ):
                version.title = title
            if event:
                session.add(ChangeEvent(kind=ChangeKind.WITHDRAWN, work_id=work_id))


@pytest.fixture
def library(sessions: Sessions) -> Library:
    return Library(sessions)


@pytest.fixture(autouse=True)
def _never_quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tests must also pass during the daily runs."""
    monkeypatch.setattr(work, "seconds_of_quiet", lambda now: 0.0)

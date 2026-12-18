"""W34: a real stale manifest entry, end to end, from the manifest to the API.

The repository re-rendered many toestand files (most in October 2017) without updating
their manifest entries: `hashcode` and `size` still describe the old file. The fixture is
one of them, recorded from the live source on 2026-12-18: BWBR0001823 toestand
`1997-01-01_0`, whose manifest declares 4,521 bytes and a SHA-512 the 37,754 bytes it
serves do not have (`recorded/manifest-BWBR0001823.xml`,
`recorded/BWBR0001823_1997-01-01_0.xml`). Both size and hash disagree, so the fetch layer
keeps the body as `unverified`; the run counts it, the health check holds the run, and
`lawc release` publishes it with the integrity on the expression and in its provenance.
"""

import hashlib
from collections.abc import AsyncIterator, Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from lawc.api.provenance import Provenance
from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.base import DocRef, SourceHttp
from lawc.collectors.nl_bwb.manifest import parse_manifest
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import Expression, Run, RunVerdict
from lawc.db.models.staging import StagedItem
from lawc.db.session import create_session_factory
from lawc.fetch import Fetcher, FetchResult, HashMismatchError, ManualClock, PriorSnapshot
from lawc.fetch.result import Integrity, IntegrityMismatch
from lawc.pipeline import release_run, run_pipeline
from lawc.runs.service import RunEnvironment

if TYPE_CHECKING:
    from tests.collectors.nl_bwb.conftest import BwbApi, Kit, MakeCollector

RECORDED = Path(__file__).resolve().parent / "recorded"
BWB_ID, LABEL = "BWBR0001823", "1997-01-01_0"
FILE = f"{BWB_ID}_{LABEL}.xml"
DECLARED_SHA512 = (
    "dcdb4c69130e9cfac7ad79683fcd701d2e9eee601a80141e9b2f5b23b4e762f6"
    "73b8e8818b7f2fc0d21d86430bbeab2eab15bef080ad88aa09ce30a6eca81b5a"
)
DECLARED_SIZE, SERVED_SIZE = 4521, 37754
LAST_MODIFIED = "Wed, 18 Oct 2017 16:02:10 GMT"  # scripted: the manifest's 2017 change time
SINCE = datetime(2026, 12, 18, tzinfo=UTC)
QUERY = "dcterms.modified>=2026-12-18"


@pytest.fixture
def api(kit: "type[Kit]") -> "BwbApi":
    api = kit.Api(
        manifests={BWB_ID: kit.recorded(f"manifest-{BWB_ID}.xml")},
        files={f"{BWB_ID}/{LABEL}": kit.recorded(FILE)},
        etags={f"{BWB_ID}/{LABEL}": '"2017"'},
        last_modified={f"{BWB_ID}/{LABEL}": LAST_MODIFIED},
    )
    row = {"id": BWB_ID, "label": LABEL, "start": "1997-01-01", "end": "9999-12-31"}
    api.sru[(QUERY, 1)] = kit.sru_response([row])
    return api


def served() -> bytes:
    return (RECORDED / FILE).read_bytes()


def test_the_recordings_are_a_stale_entry(kit: "type[Kit]") -> None:
    body = served()
    assert len(body) == SERVED_SIZE
    assert hashlib.sha512(body).hexdigest() != DECLARED_SHA512
    [entry] = parse_manifest(kit.recorded(f"manifest-{BWB_ID}.xml")).expressions
    assert (entry.label, entry.sha512, entry.size) == (LABEL, DECLARED_SHA512, DECLARED_SIZE)


@pytest.mark.parametrize(("size", "parsed"), [(None, None), ("abc", None), ("-1", None), ("0", 0)])
def test_a_missing_or_unreadable_size_declares_none(
    kit: "type[Kit]", size: str | None, parsed: int | None
) -> None:
    row: dict[str, str] = {"label": LABEL, "start": "1997-01-01", "end": "9999-12-31"}
    if size is not None:
        row["size"] = size
    [entry] = parse_manifest(kit.manifest_xml(BWB_ID, [row])).expressions
    assert entry.size == parsed


async def _discover(online: "MakeCollector", api: "BwbApi") -> list[DocRef]:
    async with online(api) as collector:
        return [ref async for ref in collector.discover(SINCE, route="sru")]


async def test_discovery_declares_the_manifests_size_with_its_hash(
    online: "MakeCollector", api: "BwbApi", pin_today: Callable[[date], None]
) -> None:
    pin_today(date(2026, 12, 18))
    [ref] = await _discover(online, api)
    assert (ref.sha512, ref.size) == (DECLARED_SHA512, DECLARED_SIZE)
    expected = ref.expected_digests()
    assert expected is not None and expected.size == DECLARED_SIZE


class _Remembered:
    """A FetchStateStore that keeps one URL's validators, so the second GET is conditional."""

    def __init__(self) -> None:
        self.kept: dict[str, PriorSnapshot] = {}

    async def prior(self, url: str) -> PriorSnapshot | None:
        return self.kept.get(url)

    async def record(self, result: FetchResult) -> None:
        if result.blob is not None:
            self.kept[result.url] = PriorSnapshot(result.blob.sha256, etag=result.etag)


async def test_the_body_is_kept_as_unverified_and_stays_so_after_a_304(
    nl_bwb: RegisteredSource, api: "BwbApi", pin_today: Callable[[date], None]
) -> None:
    pin_today(date(2026, 12, 18))
    store = InMemoryBlobStore()
    async with Fetcher(
        nl_bwb.config.host_policies(), store, transport=api.transport(), clock=ManualClock()
    ) as fetcher:
        collector = nl_bwb.create(SourceHttp(fetcher, store, _Remembered()))
        [ref] = [ref async for ref in collector.discover(SINCE, route="sru")]
        first = await collector.fetch(ref)
        again = await collector.fetch(ref)
    mismatch = IntegrityMismatch(
        algorithm="sha512",
        declared_hash=DECLARED_SHA512,
        served_hash=hashlib.sha512(served()).hexdigest(),
        declared_size=DECLARED_SIZE,
        served_size=SERVED_SIZE,
    )
    assert first.body == served() and not first.not_modified
    assert (first.integrity, first.mismatch) == (Integrity.UNVERIFIED, mismatch)
    assert first.source_last_modified == LAST_MODIFIED
    assert again.not_modified  # the stored bytes, checked against the manifest again
    assert (again.integrity, again.mismatch) == (Integrity.UNVERIFIED, mismatch)


async def test_a_304_of_the_declared_size_with_another_hash_raises(
    nl_bwb: RegisteredSource, api: "BwbApi", pin_today: Callable[[date], None]
) -> None:
    """The 304 path applies the fetch layer's rule to the stored bytes: a body of the
    declared size whose hash differs looks like corruption, so it is refused."""
    pin_today(date(2026, 12, 18))
    store = InMemoryBlobStore()
    async with Fetcher(
        nl_bwb.config.host_policies(), store, transport=api.transport(), clock=ManualClock()
    ) as fetcher:
        collector = nl_bwb.create(SourceHttp(fetcher, store, _Remembered()))
        [ref] = [ref async for ref in collector.discover(SINCE, route="sru")]
        # Stored once with nothing declared, so the second GET is conditional.
        first = await collector.fetch(ref.model_copy(update={"sha512": None, "size": None}))
        assert first.integrity is Integrity.NONE and not first.not_modified
        same_size = ref.model_copy(update={"size": SERVED_SIZE})
        with pytest.raises(HashMismatchError):
            await collector.fetch(same_size)
    assert api.requests[-1].headers.get("if-none-match") == '"2017"'


@pytest.fixture
async def env(fresh_database_url: str, api: "BwbApi") -> AsyncIterator[RunEnvironment]:
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    try:
        yield RunEnvironment(
            engine=engine,
            session_factory=create_session_factory(engine),
            blobstore=InMemoryBlobStore(),
            transport=api.transport(),
            clock=ManualClock(),
        )
    finally:
        await engine.dispose()


async def test_a_stale_entry_is_held_then_released_with_its_integrity(
    env: RunEnvironment, nl_bwb: RegisteredSource, pin_today: Callable[[date], None]
) -> None:
    pin_today(date(2026, 12, 18))
    outcome = await run_pipeline(env, nl_bwb, since=SINCE, route="sru")

    # Fetched and parsed, not a failure; one unverified of one is over the 0.05 limit.
    assert outcome.run.status == "succeeded", outcome.run.error
    assert (outcome.run.fetched, outcome.run.parsed, outcome.run.failed) == (1, 1, 0)
    assert outcome.publish.verdict is RunVerdict.HELD
    assert "1 of 1 fetched documents" in outcome.publish.reason
    assert not outcome.publish.published
    run_id = outcome.run.run_id
    async with env.session_factory() as session:
        run = await session.get(Run, run_id)
        staged = (await session.scalars(select(StagedItem.document))).one()
    assert run is not None
    assert run.stats["unverified"] == 1
    assert run.stats["failures"] == {}
    assert run.stats["fetch_outcomes"]["ok"] >= 1
    assert staged is not None
    assert staged["expression"]["metadata"]["integrity"]["status"] == "unverified"

    released = await release_run(env.session_factory, run_id, reason="stale 2017 manifest")
    assert released.published
    async with env.session_factory() as session:
        expression = (await session.scalars(select(Expression))).one()
    assert expression.source_metadata["integrity"] == {
        "status": "unverified",
        "algorithm": "sha512",
        "declared_hash": DECLARED_SHA512,
        "served_hash": hashlib.sha512(served()).hexdigest(),
        "declared_size": DECLARED_SIZE,
        "served_size": SERVED_SIZE,
        "source_last_modified": LAST_MODIFIED,
    }
    assert expression.raw_sha256 == hashlib.sha256(served()).hexdigest()
    assert Provenance.for_expression(expression, nl_bwb.config).integrity == "unverified"

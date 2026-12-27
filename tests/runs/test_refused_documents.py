"""One document never ends a run (W54, run 44 of eu_cellar).

A document that Postgres refuses, or that the publish could not store, counts as one
failed document: the others are staged and the run goes on. A database that is down, full
or out of memory still stops the run. On a private Postgres with the toy source; the
faults of the database are real ones, raised by a trigger on `staged_item`.
"""

import json
import random
import string
from dataclasses import replace
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from lawc.collectors.base import DocRef, DocRefKind
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import ProvisionVersion, Run, RunKind, RunVerdict
from lawc.db.models.staging import StagedItem
from lawc.fetch import PriorSnapshot
from lawc.pipeline import StagingSink, run_pipeline
from lawc.runs.fetch_state import DbFetchState
from lawc.runs.service import DocumentRefusedError, RunEnvironment, ensure_source

if TYPE_CHECKING:
    from tests.runs.conftest import ToyApi

RANDOM = random.Random(54)  # noqa: S311 - not for secrets


def _word(length: int) -> str:
    return "".join(RANDOM.choices(string.ascii_lowercase + string.digits, k=length))


def _body(native_id: str, **fields: Any) -> bytes:
    article = {"number": "1", "heading": None, "text": "Tekst."}
    body = {
        "schema": "toy-1",
        "id": native_id,
        "version": f"{native_id}@1",
        "language": "nl",
        "title": f"Wet {native_id}",
        "valid_from": "2026-01-01",
        "articles": [article | fields.pop("article", {})],
    }
    return json.dumps(body | fields).encode()


def _many_words() -> str:
    """Text of 800 kB whose search index would hold 1.1 MB: Postgres stops at 1 MB."""
    return " ".join(_word(9) for _ in range(80_000))


async def _run_row(env: RunEnvironment) -> Run:
    async with env.session_factory() as session:
        run = await session.scalar(select(Run).order_by(Run.id.desc()).limit(1))
    assert run is not None
    return run


async def _staged(env: RunEnvironment) -> list[str]:
    async with env.session_factory() as session:
        rows = await session.scalars(select(StagedItem.native_id).order_by(StagedItem.id))
        return list(rows)


async def _trigger(engine: AsyncEngine, action: str) -> None:
    """Make the database do `action` when a run stages document M."""
    async with engine.begin() as connection:
        await connection.execute(
            text(
                "CREATE FUNCTION fault() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
                f"IF NEW.native_id = 'M' THEN {action}; END IF; RETURN NEW; END $$"
            )
        )
        await connection.execute(
            text(
                "CREATE TRIGGER fault AFTER INSERT ON staged_item "
                "FOR EACH ROW EXECUTE FUNCTION fault()"
            )
        )


# --- a fault of one document -------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("fields", "why"),
    [
        ({"article": {"text": "Magister\0"}}, "cannot be converted to text"),
        ({"article": {"heading": "Kop\0"}}, "cannot be converted to text"),
        ({"title": "Wet\0"}, "cannot be converted to text"),
        ({"article": {"text": "half \ud83d"}}, "invalid input syntax for type json"),
        ({"title": "half \udc00"}, "invalid input syntax for type json"),
        ({"article": {"number": _word(9000)}}, "path of a provision is 9,003 bytes"),
        ({"version": _word(9000)}, "version id is 9,000 bytes"),
    ],
    ids=["nul-text", "nul-heading", "nul-title", "half-text", "half-title", "path", "version"],
)
async def test_a_document_the_database_refuses_fails_alone(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    fields: dict[str, Any],
    why: str,
) -> None:
    toy_api.add("A")
    toy_api.add("M", _body("M", **fields))
    toy_api.add("Z")

    outcome = (await run_pipeline(run_env, toy)).run

    assert (outcome.status, outcome.parsed, outcome.failed) == ("succeeded", 2, 1), outcome.error
    assert await _staged(run_env) == ["A", "Z"]
    stats = (await _run_row(run_env)).stats
    assert stats["failures"] == {"invalid_document": 1}
    [failed] = stats["failed_documents"]
    assert (failed["native_id"], failed["stage"]) == ("M", "invalid_document")
    assert why in failed["reason"]
    assert stats["failed_snapshots"] == [[failed["expression_native_id"], failed["raw_sha256"]]]
    assert stats["required_fields"]["expression.title"]["total"] == 2  # only what was staged


async def test_a_provision_too_large_for_the_search_index_fails_at_collecting(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """The publish would fail on it, and quarantine every other document with it."""
    good = [f"G{number}" for number in range(25)]
    for name in good:
        toy_api.add(name)
    articles = [
        {"number": "1", "heading": None, "text": "Tekst."},
        {"number": "2", "heading": None, "text": _many_words()},
    ]
    toy_api.add("M", _body("M", articles=articles))
    toy_api.add("Z", _body("Z", article={"text": "vaak dezelfde woorden " * 60_000}))

    outcome = await run_pipeline(run_env, toy)

    assert outcome.publish is not None
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason
    assert await _staged(run_env) == [*good, "Z"]
    [failed] = (await _run_row(run_env)).stats["failed_documents"]
    assert "provision art2" in failed["reason"]
    assert "799,999 characters" in failed["reason"]
    assert "max 1048575 bytes" in failed["reason"]
    async with run_env.session_factory() as session:
        texts = await session.scalars(select(ProvisionVersion.text))
        assert max(map(len, texts)) > 1_000_000  # long, but few different words


async def test_a_nul_in_an_id_is_recorded_and_the_run_goes_on(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    toy_api.add("M\0N", _body("M\0N"))
    toy_api.documents["M%00N"] = toy_api.documents["M\0N"]
    toy_api.add("Z")

    outcome = (await run_pipeline(run_env, toy)).run

    assert (outcome.status, outcome.failed) == ("succeeded", 1), outcome.error
    assert await _staged(run_env) == ["A", "Z"]
    [failed] = (await _run_row(run_env)).stats["failed_documents"]
    assert failed["native_id"] == "M\ufffdN"


async def test_a_withdrawal_the_database_refuses_fails_alone(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    toy_api.withdraw("M")
    toy_api.items[-1]["reason"] = "Verwijderd\0"
    toy_api.add("Z")

    outcome = (await run_pipeline(run_env, toy)).run

    assert (outcome.status, outcome.failed) == ("succeeded", 1), outcome.error
    assert await _staged(run_env) == ["A", "Z"]


async def test_half_a_surrogate_pair_in_an_id_is_refused_too(
    run_env: RunEnvironment, toy: RegisteredSource
) -> None:
    """It never reaches Postgres: the driver cannot encode it."""
    sink = StagingSink(run_env.session_factory)
    ref = DocRef(native_id="M", kind=DocRefKind.WITHDRAWN)
    half = ref.model_copy(update={"native_id": "M\ud800"})
    with pytest.raises(DocumentRefusedError, match="surrogates not allowed"):
        await sink.withdrawal(1, half)


async def test_a_run_that_ends_on_text_the_database_refuses_is_still_closed(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def discover(self: Any, since: Any, *, route: str | None = None) -> Any:
        msg = "the feed broke at \0 and \ud800"
        raise ValueError(msg)
        yield  # an async generator

    monkeypatch.setattr(toy.collector_class, "discover", discover)

    outcome = (await run_pipeline(run_env, toy)).run

    row = await _run_row(run_env)
    assert (outcome.status, row.status) == ("failed", "failed")
    assert row.error == "ValueError: the feed broke at \ufffd and \ufffd"


# --- a fault of the database -------------------------------------------------------------- #


def _raise(code: str) -> str:
    return f"RAISE EXCEPTION 'a fault' USING ERRCODE = '{code}'"


@pytest.mark.parametrize("code", ["22000", "54000"], ids=["bad-data", "over-a-limit"])
async def test_a_refusal_inside_the_transaction_leaves_the_others_stored(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", code: str
) -> None:
    """The trigger fires after the insert: the row is undone, its neighbours stay."""
    for name in ("A", "M", "Z"):
        toy_api.add(name)
    await ensure_source(run_env, toy)
    await _trigger(run_env.engine, _raise(code))

    outcome = (await run_pipeline(run_env, toy)).run

    assert (outcome.status, outcome.parsed, outcome.failed) == ("succeeded", 2, 1), outcome.error
    assert await _staged(run_env) == ["A", "Z"]


@pytest.mark.parametrize(
    "action",
    [
        _raise("53100"),
        _raise("53200"),
        _raise("57P03"),
        _raise("XX000"),
        "PERFORM pg_terminate_backend(pg_backend_pid())",
    ],
    ids=["disk-full", "out-of-memory", "cannot-connect-now", "internal-error", "connection-lost"],
)
async def test_a_database_in_trouble_stops_the_run(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", action: str
) -> None:
    for name in ("A", "M", "Z"):
        toy_api.add(name)
    await ensure_source(run_env, toy)
    await _trigger(run_env.engine, action)

    outcome = (await run_pipeline(run_env, toy)).run

    assert (outcome.status, outcome.failed) == ("failed", 0)
    assert await _staged(run_env) == ["A"]
    assert "/docs/Z.json" not in [request.url.path for request in toy_api.requests]
    assert (await _run_row(run_env)).verdict is RunVerdict.QUARANTINED


async def test_a_connection_lost_before_a_download_stops_the_run(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """Otherwise every later document counts as a failed download, and the run finishes."""
    for name in ("A", "M", "Z"):
        toy_api.add(name)
    source_id = await ensure_source(run_env, toy)

    class Lost(DbFetchState):
        async def prior(self, url: str) -> PriorSnapshot | None:
            if url.endswith("/M.json"):
                async with run_env.session_factory() as session:
                    await session.execute(text("SELECT pg_terminate_backend(pg_backend_pid())"))
            return await super().prior(url)

    env = replace(run_env, fetch_state_store=Lost(run_env.session_factory, source_id))

    outcome = (await run_pipeline(env, toy, kind=RunKind.MANUAL)).run

    assert (outcome.status, outcome.failed) == ("failed", 0)
    assert await _staged(run_env) == ["A"]

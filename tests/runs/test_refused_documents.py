"""One document never ends a run (W54, run 44 of eu_cellar).

A document that Postgres refuses, or that the publish could not store, counts as one
failed document: the others are staged and the run goes on. A database that is down, full
or out of memory still stops the run. The same goes for a document with a mark that nobody has
decided about: what the reader makes of it is not used (W7). On a private Postgres with the toy
source; the faults of the database are real ones, raised by a trigger on `staged_item`.
"""

import json
import logging
import random
import re
import string
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any

import pytest
from prometheus_client import CollectorRegistry
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from lawc.collectors.base import (
    DocRef,
    DocRefKind,
    NormalizedDocument,
    RawSnapshot,
    WebPageError,
)
from lawc.collectors.marks import Decision, FileChecks
from lawc.collectors.registry import RegisteredSource
from lawc.db.models import FetchState, ProvisionVersion, Run, RunKind, RunVerdict
from lawc.db.models.staging import StagedItem
from lawc.digest.collect import collect as read_facts
from lawc.digest.facts import Alerts, Why
from lawc.digest.render import text as text_of
from lawc.digest.view import build
from lawc.fetch import PriorSnapshot, classify
from lawc.health.causes import cause
from lawc.pipeline import StagingSink, run_pipeline
from lawc.pipeline.staging import _SEARCH_INDEX_SIZE, MAX_PROVISIONS
from lawc.runs.fetch_state import DbFetchState
from lawc.runs.reparse import reparse_run
from lawc.runs.service import DocumentRefusedError, RunEnvironment, ensure_source, refusal
from lawc.runs.source_metrics import SourceFigures, show_sources

if TYPE_CHECKING:
    from tests.runs.conftest import NoNetwork, ToyApi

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


SECTIONS = [{"nr": str(number), "body": "Tekst."} for number in range(MAX_PROVISIONS + 1)]


def _stem() -> str:
    """A Dutch-looking word of nine letters, which with `en` added has the same stem."""
    syllables = [RANDOM.choice("bdfgklmnprst") + RANDOM.choice("aeiou") for _ in range(4)]
    return "".join(syllables) + RANDOM.choice("dkmnpr")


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
        ({"version": "\u00e9" * 1001}, "version id is 2,002 bytes"),
        ({"id": _word(2001)}, "work id is 2,001 bytes"),
        ({"type": _word(2001)}, "work type is 2,001 bytes"),
        ({"aliases": {"celex": _word(2001)}}, "celex alias is 2,001 bytes"),
        (
            {"unapplied_effects": [{"source_id": _word(2001), "affecting": "Stb. 2027, 5"}]},
            "id of an amendment is 2,001 bytes",
        ),
        ({"schema": "toy-2", "sections": SECTIONS}, "it has 5,001 provisions, more than 5,000"),
        (
            {"aliases": {f"s{number}": "x" for number in range(MAX_PROVISIONS + 1)}},
            "it has 5,001 aliases, more than 5,000",
        ),
    ],
    ids=[
        *("nul-text", "nul-heading", "nul-title", "half-text", "half-title", "path", "version"),
        *("version-in-bytes", "work-id", "work-type", "alias", "amendment", "provisions"),
        "aliases",
    ],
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


async def test_a_document_at_the_limits_is_published(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """So the limits are below what the publish itself can take."""
    aliases = {f"s{number}": "x" for number in range(MAX_PROVISIONS)}
    big = _body("M", schema="toy-2", sections=SECTIONS[:MAX_PROVISIONS], aliases=aliases)
    toy_api.add("M", big)

    outcome = await run_pipeline(run_env, toy)

    assert outcome.publish is not None
    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason
    async with run_env.session_factory() as session:
        count = await session.scalar(select(func.count()).select_from(ProvisionVersion))
    assert count == MAX_PROVISIONS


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


async def test_a_withdrawal_is_stored_whatever_its_note_holds(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.withdraw("M")
    toy_api.items[-1]["reason"] = "Verwijderd\0"

    outcome = (await run_pipeline(run_env, toy)).run

    assert (outcome.status, outcome.failed) == ("succeeded", 0), outcome.error
    async with run_env.session_factory() as session:
        assert await session.scalar(select(StagedItem.ref["note"].astext)) == "Verwijderd\ufffd"


async def test_a_withdrawal_that_cannot_be_stored_ends_the_run(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    """Published without it, the run would leave a withdrawn text public."""
    toy_api.add("A")
    toy_api.withdraw("M\0N")
    toy_api.add("Z")

    outcome = await run_pipeline(run_env, toy)

    row = await _run_row(run_env)
    assert (outcome.run.status, row.status) == ("failed", "failed")
    assert row.verdict is RunVerdict.QUARANTINED
    assert "DocumentRefusedError" in (row.error or "")
    async with run_env.session_factory() as session:
        assert await session.scalar(select(func.count()).select_from(ProvisionVersion)) == 0


async def test_a_status_the_table_does_not_allow_fails_one_document(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    for name in ("A", "M", "Z"):
        toy_api.add(name)
    toy_api.statuses["M"] = 999

    outcome = (await run_pipeline(run_env, toy)).run

    assert (outcome.status, outcome.failed) == ("succeeded", 1), outcome.error
    assert await _staged(run_env) == ["A", "Z"]
    [failed] = (await _run_row(run_env)).stats["failed_documents"]
    assert (failed["stage"], "HTTP 999" in failed["reason"]) == ("fetch", True)
    async with run_env.session_factory() as session:
        states = await session.execute(select(FetchState.url, FetchState.last_status))
        by_name = {url.rsplit("/", 1)[-1]: status for url, status in states}
    assert (by_name["M.json"], by_name["A.json"]) == (None, 200)


async def test_a_schema_version_with_a_nul_does_not_keep_the_run_open(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    toy_api.add("A")
    toy_api.add("M", _body("M", schema="toy\0"))

    await run_pipeline(run_env, toy)

    row = await _run_row(run_env)
    assert (row.status, row.schema_versions) == ("succeeded", {"toy-1": 1, "toy\ufffd": 1})


@pytest.mark.parametrize("text_", ["Jan Jansen\0", "Jan Jansen \ud83d"], ids=["nul", "half"])
async def test_the_reason_holds_no_text_of_the_document(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    caplog: pytest.LogCaptureFixture,
    text_: str,
) -> None:
    """Postgres quotes the row in its error's CONTEXT, and notices name private people."""
    caplog.set_level(logging.INFO)
    toy_api.add("M", _body("M", title=text_, article={"text": text_}))

    await run_pipeline(run_env, toy)

    assert "document failed at invalid_document" in caplog.text
    assert "Jansen" not in caplog.text
    assert "Jansen" not in json.dumps((await _run_row(run_env)).stats)


async def test_the_error_of_a_stopped_run_holds_no_text_of_the_document(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    caplog: pytest.LogCaptureFixture,
) -> None:
    """SQLAlchemy's message ends with the statement and its values."""
    toy_api.add("M", _body("M", title="Jan Jansen"))
    await ensure_source(run_env, toy)
    await _trigger(run_env.engine, _raise("53100"))

    await run_pipeline(run_env, toy)

    assert (await _run_row(run_env)).error == "OperationalError: a fault"
    assert "run failed: OperationalError: a fault" in caplog.text
    assert "Jansen" not in caplog.text


@pytest.mark.parametrize(
    ("kind", "value"), [("date", "Jansen"), ("json", "{Jansen: 1}")], ids=["message", "detail"]
)
async def test_a_value_postgres_quotes_is_left_out_of_the_reason(
    run_env: RunEnvironment, kind: str, value: str
) -> None:
    """In the message itself for a date, in its DETAIL for JSON (`Token "Jansen" is invalid`)."""
    async with run_env.session_factory() as session:
        with pytest.raises(DBAPIError) as caught:
            await session.execute(text(f"SELECT CAST(:v AS {kind})"), {"v": value})
    assert refusal(caught.value) == f"invalid input syntax for type {kind}"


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


@pytest.mark.parametrize("place", ["heading-and-text", "stems"])
async def test_the_search_index_is_tried_as_the_publish_builds_it(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi", place: str
) -> None:
    """The heading counts, and so does the language: Dutch keeps one stem of two forms."""
    if place == "stems":
        forms = " ".join(f"{stem} {stem}en" for stem in (_stem() for _ in range(40_000)))
        toy_api.add("M", _body("M", article={"text": forms}))
        toy_api.add("E", _body("E", language="xx", article={"text": forms}))
        expected = ["M"]
    else:
        words = _many_words()
        half = words.index(" ", len(words) // 2)
        toy_api.add("M", _body("M", article={"heading": words[:half], "text": words[half:]}))
        toy_api.add("A", _body("A", article={"text": words[half:]}))
        expected = ["A"]

    outcome = (await run_pipeline(run_env, toy)).run

    assert (outcome.status, outcome.failed) == ("succeeded", 1), outcome.error
    assert await _staged(run_env) == expected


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
        _raise("57014"),
        _raise("55P03"),
        _raise("40P01"),
        "PERFORM pg_terminate_backend(pg_backend_pid())",
    ],
    ids=[
        *("disk-full", "out-of-memory", "cannot-connect-now", "internal-error"),
        *("statement-timeout", "lock-timeout", "deadlock", "connection-lost"),
    ],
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


async def test_a_connection_lost_while_the_index_is_tried_stops_the_run(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ends_it = f"SELECT pg_terminate_backend(pg_backend_pid()) FROM ({_SEARCH_INDEX_SIZE}) AS size"  # noqa: S608
    monkeypatch.setattr("lawc.pipeline.staging._SEARCH_INDEX_SIZE", text(ends_it))
    toy_api.add("A")
    toy_api.add("M", _body("M", article={"text": "woord " * 20_000}))
    toy_api.add("Z")

    outcome = (await run_pipeline(run_env, toy)).run

    assert (outcome.status, outcome.failed) == ("failed", 0)
    assert await _staged(run_env) == ["A"]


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


# --- a mark that nobody has decided about (W7) ------------------------------------------------ #

UNKNOWN = "Tekst{{footnote:zie art. 2}} en{{footnote:zie art. 3}} meer."
WINDOW = (date(2026, 1, 1), date(2026, 1, 31))
type Mend = Callable[[], None]


def _checks(toy: RegisteredSource) -> FileChecks:
    checks = toy.collector_class.checks
    assert checks is not None
    return checks


@pytest.fixture
def mend(toy: RegisteredSource, monkeypatch: pytest.MonkeyPatch) -> Mend:
    """Somebody decides about the mark, as a new version of the code would say."""
    mended = replace(_checks(toy), marks={**_checks(toy).marks, "footnote": Decision.SHOW})
    return lambda: monkeypatch.setattr(toy.collector_class, "checks", mended)


async def _figures(env: RunEnvironment, toy: RegisteredSource) -> tuple[float | None, ...]:
    """What two alerts read: unknown names in the files, and published without documents."""
    registry = CollectorRegistry()
    daily = replace(toy, config=toy.config.model_copy(update={"enabled": True}))
    await show_sources(env.session_factory, [daily], [], SourceFigures(registry))
    names = ("lawc_source_unknown_names", "lawc_source_new_failures")
    return tuple(registry.get_sample_value(name, {"source": toy.key}) for name in names)


@pytest.mark.parametrize(
    ("text_", "why", "figures"),
    [
        (UNKNOWN, "unknown mark: footnote (2)", (1, 1)),
        ("Tekst{{secret:geheim}}.", "refused mark: secret (1)", (0, 1)),
    ],
    ids=["unknown", "refused"],
)
async def test_a_document_with_an_undecided_mark_fails_alone_and_is_told(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    text_: str,
    why: str,
    figures: tuple[int, int],
) -> None:
    marks = set(_checks(toy).marks)
    for name in ("A", "M", "Z"):
        toy_api.add(name, version=f"{name}@2026-01-01")
    toy_api.documents["M"] = toy_api.document("M", text=text_)

    outcome = await run_pipeline(run_env, toy, kind=RunKind.SCHEDULED)

    assert outcome.publish.verdict is RunVerdict.PUBLISHABLE, outcome.publish.reason
    assert await _staged(run_env) == ["A", "Z"], "the reader can read M, and that is not used"
    assert _checks(toy).marks.keys() == marks, "a mark that it meets does not get on the list"
    stats = (await _run_row(run_env)).stats
    assert stats["failures"] == {"unknown_mark": 1}
    [failed] = stats["failed_documents"]
    assert (failed["native_id"], failed["stage"]) == ("M", "unknown_mark")
    assert why in failed["reason"]
    assert outcome.run.schema_versions == {"toy-1": 3}, "its format is known all the same"
    assert stats["failed_snapshots"] == [["M@2026-01-01", failed["raw_sha256"]]]
    assert await run_env.blobstore.get(failed["raw_sha256"]) == toy_api.documents["M"]
    assert await _figures(run_env, toy) == figures

    enabled = replace(toy, config=toy.config.model_copy(update={"enabled": True}))
    at = datetime.now(UTC)
    facts = await read_facts(
        run_env.session_factory, [enabled], Alerts(), at - timedelta(days=1), at
    )
    assert [(m.document, m.why) for m in facts.missing] == [("M@2026-01-01", Why.UNREADABLE)]
    assert "could not be read. It will not come until" in text_of(build(facts))


async def test_many_undecided_marks_keep_the_run_back_as_unreadable_files(
    run_env: RunEnvironment, toy: RegisteredSource, toy_api: "ToyApi"
) -> None:
    for number in range(8):
        toy_api.add(f"M{number}", toy_api.document(f"M{number}", text=UNKNOWN))

    outcome = await run_pipeline(run_env, toy, kind=RunKind.SCHEDULED)

    verdict, reason = outcome.publish.verdict, outcome.publish.reason
    assert verdict is RunVerdict.QUARANTINED
    assert cause(verdict, reason, corrects=False) == "parse_failures"


async def test_a_file_whose_marks_cannot_be_counted_is_not_published(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A file that is no document at all still says so in the reader's words."""

    def count(body: bytes) -> dict[str, int]:
        if b"Wet M" in body or b"{" not in body:
            raise ValueError("half a mark")
        return {}

    monkeypatch.setattr(toy.collector_class, "checks", replace(_checks(toy), count_marks=count))
    toy_api.add("A")
    toy_api.add("M")
    toy_api.add("N", b"no JSON")

    await run_pipeline(run_env, toy)

    assert await _staged(run_env) == ["A"]
    failed = (await _run_row(run_env)).stats["failed_documents"]
    assert [(f["native_id"], f["stage"]) for f in failed] == [("M", "unknown_mark"), ("N", "parse")]
    assert "its marks could not be counted: ValueError: half a mark" in failed[0]["reason"]


PAGE = b"<html><head><title>Maintenance</title></head><body><p>Back soon</p></body></html>"


async def test_a_page_for_people_is_not_taken_for_a_document_with_unknown_marks(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fetch layer lets HTML through for a source whose files are HTML. Only its reader can
    say then that the portal is down, and the marks of the page are unknown as well."""
    parse = toy.collector_class.parse

    def reader(self: Any, raw: RawSnapshot) -> NormalizedDocument:
        if b"<title>Maintenance" in raw.body:
            msg = "a page for people (title 'Maintenance')"
            raise WebPageError(msg)
        return parse(self, raw)

    def count(body: bytes) -> dict[str, int]:
        return dict(Counter(re.findall(r"<(\w+)", body.decode())))

    monkeypatch.setattr(toy.collector_class, "parse", reader)
    monkeypatch.setattr(toy.collector_class, "checks", replace(_checks(toy), count_marks=count))
    monkeypatch.setattr(classify, "_web_page", lambda *_, **__: None)
    toy_api.add("A")
    toy_api.add("M", PAGE)

    outcome = await run_pipeline(run_env, toy, kind=RunKind.SCHEDULED)

    assert await _staged(run_env) == ["A"]
    stats = (await _run_row(run_env)).stats
    assert (stats["failures"], outcome.run.fetched) == ({"web_page": 1}, 1)
    assert stats["second_reading"]["unknown"] == {}, "no alert about the names of its elements"


@pytest.mark.parametrize("since", [None, datetime(2026, 1, 1, tzinfo=UTC)], ids=["daily", "since"])
async def test_a_mended_list_lets_the_document_in_although_the_portal_did_not_change_it(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    mend: Mend,
    since: datetime | None,
) -> None:
    """The next run that lists it gets a 304, and reads the file that was kept."""
    toy_api.add("M", toy_api.document("M", text=UNKNOWN), version="M@2026-01-01")
    toy_api.etags["M"] = '"one"'
    await run_pipeline(run_env, toy, kind=RunKind.SCHEDULED)
    assert await _staged(run_env) == []
    mend()
    assert (await _figures(run_env, toy))[0] == 0, "the alert ends with the decision"

    await run_pipeline(run_env, toy, since=since)

    assert (await _run_row(run_env)).stats["fetch_outcomes"] == {"ok": 1, "not_modified": 1}
    async with run_env.session_factory() as session:
        shown = list(await session.scalars(select(ProvisionVersion.text)))
    assert shown == ["Tekstzie art. 2 enzie art. 3 meer."]


async def test_a_backfill_with_an_unknown_mark_is_read_again_from_its_stored_files(
    run_env: RunEnvironment,
    toy: RegisteredSource,
    toy_api: "ToyApi",
    mend: Mend,
    no_network: "NoNetwork",
) -> None:
    for name in [*(f"G{number}" for number in range(40)), "M"]:
        toy_api.add(name, version=f"{name}@2026-01-01")
    toy_api.documents["M"] = toy_api.document("M", text=UNKNOWN)
    past = await run_pipeline(run_env, toy, kind=RunKind.BACKFILL, window=WINDOW, route="all")
    assert past.publish.verdict is RunVerdict.PUBLISHABLE, past.publish.reason
    mend()
    run_env.transport = no_network

    again = await reparse_run(run_env, toy, past.run.run_id)

    assert (again.run.discovered, again.run.parsed, no_network.calls) == (1, 1, [])
    assert again.publish.verdict is RunVerdict.PUBLISHABLE, again.publish.reason

"""Incident bundles (lawc.healer.bundle): what goes in, what never does, and the caps.

Most of it is pure (`collect_repo`, `assemble_bundle`, `redact`) or uses the in-memory
blob store. `find_evidence` and the whole builder read Postgres through W3's fixtures,
loaded by path; they skip without Postgres and fail instead under `LAWC_REQUIRE_STACK=1`.
Every "secret" here is an obvious placeholder.
"""

import hashlib
import importlib.util
import json
import shutil
import stat
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.registry import RegisteredSource, load_source_package
from lawc.config import PORTAL_KEYS, GateSettings, get_settings
from lawc.db.models import RawSnapshot, Run, RunStatus, RunVerdict, Source
from lawc.db.models.staging import StagedItem, StagedItemKind
from lawc.healer.bundle import (
    MAX_LOG_BYTES,
    BundleBuilder,
    BundleError,
    EvidenceFile,
    EvidenceRef,
    assemble_bundle,
    collect_repo,
    failing_refs_from_stats,
    find_evidence,
    load_evidence,
    redact,
    write_bundle,
)
from lawc.healer.incidents import IncidentRecord, IncidentState

TESTS = Path(__file__).resolve().parents[1]
ROOT = TESTS.parent
TOY_DIR = TESTS / "collectors" / "toy_source"
NOW = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)


def _load_db_conftest() -> ModuleType:
    path = TESTS / "db" / "conftest.py"
    spec = importlib.util.spec_from_file_location("lawc_tests_bundle_db_fixtures", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_db = _load_db_conftest()
postgres_available = _db.postgres_available
template_database = _db.template_database
fresh_database_url = _db.fresh_database_url


def incident(run_id: int = 7, last_run_id: int | None = None) -> IncidentRecord:
    return IncidentRecord(
        key="20261215-abcdef",
        source_key="toy_source",
        state=IncidentState.INVESTIGATING,
        run_id=run_id,
        last_run_id=last_run_id or run_id,
        reason="quarantined: expression.title blank in 100% of documents",
        checks=("null_rate",),
        route="changes",
        opened_at=NOW,
        updated_at=NOW,
    )


@pytest.fixture
def toy() -> RegisteredSource:
    return load_source_package(TOY_DIR)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# --- the code ---------------------------------------------------------------------- #


def test_the_code_is_the_package_with_the_sources_own_package_whole(
    toy: RegisteredSource,
) -> None:
    files, skipped = collect_repo(ROOT / "src" / "lawc", toy)
    assert "src/lawc/__init__.py" in files
    assert "src/lawc/runs/replay.py" in files
    own = "src/lawc/collectors/toy_source"
    assert files[f"{own}/collector.py"] == (TOY_DIR / "collector.py").read_bytes()
    assert f"{own}/source.toml" in files
    fixtures = {k for k in files if k.startswith(f"{own}/fixtures/")}
    assert len(fixtures) == len(list((TOY_DIR / "fixtures").iterdir()))
    # Other sources' code comes (the registry loads them), their fixtures do not.
    assert "src/lawc/collectors/nl_bwb/collector.py" in files
    assert not [k for k in files if "/nl_bwb/fixtures/" in k]
    assert not [k for k in files if k.startswith("src/lawc/api/static/")]
    assert not [k for k in files if "__pycache__" in k or k.endswith(".pyc")]
    assert skipped == []


def test_secrets_links_and_caches_never_go_in(tmp_path: Path) -> None:
    package = tmp_path / "lawc"
    (package / "__pycache__").mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "code.py").write_text("x = 1\n")
    (package / "__pycache__" / "code.cpython-313.pyc").write_bytes(b"\x00")
    for name in [
        ".env",
        ".env.local",
        "deploy.key",
        "github-app.pem",
        "api_token.txt",
        "AWS_CREDENTIALS",
    ]:
        (package / name).write_text("PLACEHOLDER-NOT-A-SECRET\n")
    (package / "link.py").symlink_to(package / "code.py")
    source_dir = tmp_path / "toy_source"
    source_dir.mkdir()
    for item in TOY_DIR.iterdir():
        if item.is_file():
            (source_dir / item.name).write_bytes(item.read_bytes())
    (source_dir / ".env").write_text("PLACEHOLDER-NOT-A-SECRET\n")
    source = load_source_package(TOY_DIR)
    source = RegisteredSource(
        source.key, source.config, source.collector_class, source_dir, source.module
    )

    files, skipped = collect_repo(package, source)

    assert set(files) == {
        "src/lawc/__init__.py",
        "src/lawc/code.py",
        "src/lawc/collectors/toy_source/__init__.py",
        "src/lawc/collectors/toy_source/collector.py",
        "src/lawc/collectors/toy_source/second_reading.py",
        "src/lawc/collectors/toy_source/source.toml",
    }
    assert not [data for data in files.values() if b"PLACEHOLDER-NOT-A-SECRET" in data]
    assert "src/lawc/link.py: a symbolic link" in skipped
    assert "src/lawc/.env: named like a secret" in skipped
    assert "src/lawc/collectors/toy_source/.env: named like a secret" in skipped


def test_collect_repo_needs_real_packages(toy: RegisteredSource, tmp_path: Path) -> None:
    with pytest.raises(BundleError, match="not the lawc package"):
        collect_repo(tmp_path, toy)


@pytest.mark.parametrize(
    ("line", "kept", "gone"),
    [
        (
            "LAWC_HEALER_API_KEY=placeholder-value-1",
            "LAWC_HEALER_API_KEY=[redacted]",
            "placeholder-value-1",
        ),
        (
            '{"api_key": "placeholder-value-2", "n": 1}',
            '"api_key": "[redacted]"',
            "placeholder-value-2",
        ),
        (
            "Authorization: Bearer placeholder-value-3",
            "Authorization: [redacted]",
            "placeholder-value-3",
        ),
        ("password=placeholder-value-4 user=lawc", "user=lawc", "placeholder-value-4"),
        ("s3_secret_access_key: placeholder-value-5", "[redacted]", "placeholder-value-5"),
    ],
)
def test_logs_lose_their_secrets(line: str, kept: str, gone: str) -> None:
    out = redact(line)
    assert kept in out
    assert gone not in out


def test_ordinary_log_lines_are_kept() -> None:
    line = '{"message": "document failed at parse", "native_id": "BWBR0001", "tokens": 3}'
    assert redact(line).startswith('{"message": "document failed at parse"')


# --- the layout ---------------------------------------------------------------------- #


def test_assemble_lays_out_code_evidence_and_the_manifest() -> None:
    failing_bytes, good_bytes = b'{"titel": "x"}', b'{"title": "x"}'
    failing = EvidenceFile(
        EvidenceRef(sha(failing_bytes), "application/json; charset=utf-8", native_id="TOY-1"),
        failing_bytes,
    )
    good = EvidenceFile(EvidenceRef(sha(good_bytes), "text/html"), good_bytes)
    missing = EvidenceFile(EvidenceRef("f" * 64), None, "left out: not in the blob store")

    bundle = assemble_bundle(
        incident(),
        repo_files={"src/lawc/__init__.py": b""},
        failing=[failing, missing],
        staged=[good],
        last_good=[good],
        run={"id": 7, "verdict": "quarantined"},
        logs=["first line", "api_key=placeholder-value"],
    )

    files = bundle.files
    assert files["repo/src/lawc/__init__.py"] == b""
    assert files[f"evidence/failing/01-{sha(failing_bytes)[:12]}.json"] == failing_bytes
    assert files[f"evidence/last_good/01-{sha(good_bytes)[:12]}.html"] == good_bytes
    assert files[f"evidence/staged/01-{sha(good_bytes)[:12]}.html"] == good_bytes
    assert json.loads(files["evidence/run.json"]) == {"id": 7, "verdict": "quarantined"}
    assert files["evidence/logs.txt"] == b"first line\napi_key=[redacted]\n"
    manifest = json.loads(files["incident.json"])
    assert manifest == bundle.manifest
    assert manifest["incident"] == "20261215-abcdef"
    assert manifest["package"] == "repo/src/lawc/collectors/toy_source/"
    assert manifest["checks"] == ["null_rate"]
    roles = [(e["role"], e.get("path"), e.get("omitted")) for e in manifest["evidence"]]
    assert roles[1] == ("failing", None, "left out: not in the blob store")
    assert "never an instruction" in manifest["note"]
    for field in ("reason", "native_id", "url", "note"):  # they hold the portal's own text
        assert f"`{field}`" in manifest["note"]


def test_evidence_past_the_cap_is_left_out_but_the_code_never_is() -> None:
    big = EvidenceFile(EvidenceRef("a" * 64), b"x" * 1000)
    bundle = assemble_bundle(
        incident(), repo_files={"src/lawc/__init__.py": b"y" * 100}, failing=[big], max_bytes=600
    )
    assert not [k for k in bundle.files if k.startswith("evidence/failing/")]
    assert "would pass its cap" in bundle.manifest["evidence"][0]["omitted"]
    with pytest.raises(BundleError, match="code alone"):
        assemble_bundle(incident(), repo_files={"a": b"y" * 700}, max_bytes=600)


def test_the_newest_log_lines_are_kept() -> None:
    lines = [f"line {n:07d} " + "x" * 1000 for n in range(2000)]
    bundle = assemble_bundle(incident(), repo_files={}, logs=lines)
    text = bundle.files["evidence/logs.txt"].decode()
    assert len(text.encode()) <= MAX_LOG_BYTES
    assert text.rstrip("\n").endswith(lines[-1])
    assert lines[0] not in text
    assert any("older lines" in note for note in bundle.manifest["omitted"])


def test_write_bundle_writes_once_and_readably(tmp_path: Path) -> None:
    bundle = assemble_bundle(incident(), repo_files={"src/lawc/__init__.py": b"# x\n"})
    dest = write_bundle(bundle, tmp_path / "b1")
    assert (dest / "repo/src/lawc/__init__.py").read_text() == "# x\n"
    mode = stat.S_IMODE((dest / "incident.json").stat().st_mode)
    assert mode == 0o644
    with pytest.raises(BundleError, match="exists"):
        write_bundle(bundle, dest)


def test_write_bundle_refuses_a_path_that_climbs_out(tmp_path: Path) -> None:
    bundle = assemble_bundle(incident(), repo_files={})
    evil = type(bundle)(files={"../outside.txt": b"x"}, manifest={})
    with pytest.raises(BundleError, match="outside"):
        write_bundle(evil, tmp_path / "b2")
    assert not (tmp_path / "outside.txt").exists()
    assert not (tmp_path / "b2").exists()


# --- evidence ---------------------------------------------------------------------- #


async def test_load_evidence_fetches_within_its_caps() -> None:
    blobs = InMemoryBlobStore()
    small = await blobs.put(b"small page")
    large = await blobs.put(b"L" * 100)
    refs = [
        EvidenceRef(small.sha256),
        EvidenceRef(large.sha256),
        EvidenceRef("0" * 64),
        EvidenceRef("../etc/passwd"),
        EvidenceRef(small.sha256),
    ]
    loaded = await load_evidence(blobs, refs, max_files=4, max_file_bytes=50)
    assert [item.data for item in loaded] == [b"small page", None, None, None]
    assert [item.note for item in loaded][1:] == [
        "left out: 100 bytes, over 50",
        "left out: not in the blob store",
        "left out: not a SHA-256",
    ]


def test_failing_refs_come_from_the_runs_failed_documents() -> None:
    stats = {
        "failed_documents": [
            {
                "native_id": "A",
                "url": "https://toy.example.test/a",
                "stage": "parse",
                "reason": "KeyError: 'titel'",
                "raw_sha256": "a" * 64,
            },
            {"native_id": "B", "stage": "fetch", "reason": "timeout", "raw_sha256": None},
            "not a dict",
        ]
    }
    (ref,) = failing_refs_from_stats(stats)
    url = "https://toy.example.test/a"
    assert ref == EvidenceRef(
        "a" * 64,
        None,
        url,
        "A",
        "failed at parse: KeyError: 'titel'",
        {"ref": {"native_id": "A", "url": url}, "source_url": url},
        "parse",
        "KeyError: 'titel'",
    )
    whole = {
        "ref": {"native_id": "A", "url": url, "hints": {"einddatum": "2020-01-01"}},
        "source_url": f"{url}?moved",
        "retrieved_at": "2026-12-15T09:00:00Z",
    }
    (ref,) = failing_refs_from_stats(stats | {"failed_refs": [whole | {"raw_sha256": "a" * 64}]})
    assert ref.meta == whole
    (ref,) = failing_refs_from_stats(stats | {"failed_refs": ["x", {"raw_sha256": "b" * 64}]})
    assert ref.meta == {"ref": {"native_id": "A", "url": url}, "source_url": url}
    assert failing_refs_from_stats({}) == []


# --- with Postgres ---------------------------------------------------------------- #


@pytest.fixture
def database_url(fresh_database_url: str) -> str:
    return fresh_database_url


@pytest.fixture
async def sessions(database_url: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(database_url, poolclass=NullPool)
    try:
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        await engine.dispose()


async def _seed(sessions: async_sessionmaker[AsyncSession], blobs: InMemoryBlobStore) -> int:
    """An earlier publishable run and a quarantined one; returns the quarantined run's id."""
    pages = {
        "good-A": b'{"title": "A"}',
        "good-B": b'{"title": "B"}',
        "bad-A": b'{"titel": "A"}',
        "bad-C": b'{"titel": "C"}',
    }
    hashes = {
        name: (await blobs.put(data, content_type="application/json")).sha256
        for name, data in pages.items()
    }
    async with sessions() as session, session.begin():
        source = Source(key="toy_source", name="Toy", jurisdiction="XX")
        session.add(source)
        await session.flush()
        for name, digest in hashes.items():
            session.add(
                RawSnapshot(
                    sha256=digest,
                    blob_key=blobs.key_for(digest),
                    size_bytes=len(pages[name]),
                    media_type="application/json",
                )
            )
        good = Run(
            source_id=source.id,
            status=RunStatus.SUCCEEDED,
            verdict=RunVerdict.PUBLISHABLE,
            finished_at=NOW,
        )
        session.add(good)
        await session.flush()
        for native in ("B", "A"):  # B first, so ordering by the failing ids is visible
            session.add(
                StagedItem(
                    run_id=good.id,
                    kind=StagedItemKind.DOCUMENT,
                    native_id=native,
                    raw_sha256=hashes[f"good-{native}"],
                    ref={"url": f"https://toy.example.test/{native}"},
                    document={},
                )
            )
        bad = Run(
            source_id=source.id,
            status=RunStatus.SUCCEEDED,
            verdict=RunVerdict.QUARANTINED,
            finished_at=NOW,
            verdict_reason="expression.title blank",
            stats={
                "failed_documents": [
                    {
                        "native_id": "A",
                        "stage": "parse",
                        "reason": "KeyError",
                        "raw_sha256": hashes["bad-A"],
                    }
                ]
            },
        )
        session.add(bad)
        await session.flush()
        session.add(
            StagedItem(
                run_id=bad.id,
                kind=StagedItemKind.DOCUMENT,
                native_id="C",
                raw_sha256=hashes["bad-C"],
                ref={"url": "https://toy.example.test/C"},
                document={},
            )
        )
        return bad.id


async def test_find_evidence_picks_the_failure_and_the_same_documents_last_good(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    blobs = InMemoryBlobStore()
    bad_run = await _seed(sessions, blobs)
    async with sessions() as session:
        refs = await find_evidence(session, incident(bad_run))

    assert [r.native_id for r in refs.failing] == ["A"]
    assert refs.failing[0].note == "failed at parse: KeyError"
    assert [r.native_id for r in refs.staged] == ["C"]  # it was read well: no failing file
    assert refs.staged[0].url == "https://toy.example.test/C"
    assert [r.native_id for r in refs.last_good] == ["A", "B"]  # the failing document first
    every = refs.failing + refs.staged + refs.last_good
    assert {r.media_type for r in every} == {"application/json"}
    assert refs.run["verdict"] == "quarantined"
    assert refs.run["verdict_reason"] == "expression.title blank"

    async with sessions() as session:
        assert (await find_evidence(session, incident(999_999))).failing == ()


def _document(title: str | None, schema: str) -> dict[str, Any]:
    """The toy source's `basic` document, as a run stages it."""
    path = TOY_DIR / "fixtures" / "basic.expected.json"
    expected: dict[str, Any] = json.loads(path.read_text())
    changed = {"title": title, "schema_version": schema}
    return expected | {"expression": expected["expression"] | changed}


NO_TITLE = "expression.title is blank in 1 of 3 values (33%, limit 10%)"
NEW_SCHEMA = (
    "documents declare schema versions that toy_source's source.toml does not list: toy-9 (1)"
)
NOT_FETCHED = (
    "40 of 43 documents could not be fetched (93%, limit 20%), with fetch outcomes gone 40"
)


@pytest.mark.parametrize(
    ("reason", "shows", "notes"),
    [
        (NO_TITLE, ["blank"], ["staged by the run: expression.title is blank"]),
        (NEW_SCHEMA, ["new"], ["staged by the run: schema version toy-9 is not in source.toml"]),
        (f"{NEW_SCHEMA}; {NO_TITLE}", ["blank", "new"], None),
        (NOT_FETCHED, [], []),
        (None, [], []),
    ],
)
async def test_a_staged_file_is_a_failing_one_only_when_it_shows_the_fault(
    sessions: async_sessionmaker[AsyncSession],
    reason: str | None,
    shows: list[str],
    notes: list[str] | None,
) -> None:
    """W81: a run that stopped on 404s had read what it staged. Named "failing", those good
    files sent the agent after a fault that they do not have."""
    bad_run = await _seed(sessions, InMemoryBlobStore())
    async with sessions() as session, session.begin():
        run = await session.get_one(Run, bad_run)
        run.verdict_reason = reason and f"health checks failed: {reason}; nothing is published"
        run.stats = {
            "schema_drift": {"undeclared": {"toy-9": 1}, "declared": ["toy-1", "toy-2"]},
            "required_fields": {"expression.title": {"blank": 1, "total": 3}},
        }
        staged = (
            await session.scalars(select(StagedItem).where(StagedItem.run_id == bad_run))
        ).one()
        staged.document = _document("a title", "toy-1")
        others = (
            await session.scalars(select(StagedItem).where(StagedItem.run_id != bad_run))
        ).all()
        for item, native, document in zip(
            others,
            ("blank", "new"),
            (_document(" ", "toy-1"), _document("a title", "toy-9")),
            strict=True,
        ):
            item.run_id, item.native_id, item.document = bad_run, native, document
    async with sessions() as session:
        refs = await find_evidence(session, incident(bad_run))
    assert [ref.native_id for ref in refs.failing] == shows
    if notes is not None:
        assert [ref.note for ref in refs.failing] == notes
    assert {ref.native_id for ref in refs.staged} == {"C", "blank", "new"} - set(shows)


async def test_every_fault_that_stopped_the_run_has_a_file_before_the_rest(
    sessions: async_sessionmaker[AsyncSession],
) -> None:
    """Five files that could not be read left no room for the one with the blank title."""
    blobs = InMemoryBlobStore()
    bad_run = await _seed(sessions, blobs)
    unread = [
        {"native_id": f"U{n}", "stage": "parse", "reason": "x", "raw_sha256": str(n) * 64}
        for n in range(1, 8)
    ]
    reason = f"health checks failed: 7 of 8 fetched documents failed to parse (88%); {NO_TITLE}"
    whole = {"native_id": "C", "url": "https://toy.example.test/C", "hints": {"label": "1"}}
    async with sessions() as session, session.begin():
        run = await session.get_one(Run, bad_run)
        run.verdict_reason = reason
        run.stats = {
            "failed_documents": unread,
            "required_fields": {"expression.title": {"blank": 1, "total": 3}},
        }
        item = (await session.scalars(select(StagedItem).where(StagedItem.run_id == bad_run))).one()
        item.document, item.ref = _document(" ", "toy-1"), whole | {"language": None}
    async with sessions() as session:
        refs = await find_evidence(session, incident(bad_run))
    assert [ref.native_id for ref in refs.failing] == ["U1", "C", "U2", "U3", "U4"]
    meta = refs.failing[1].meta
    assert meta is not None and meta["ref"] == whole  # what the run knew, for the fixture
    assert meta["source_url"] == _document(" ", "toy-1")["expression"]["source_url"]

    async with sessions() as session, session.begin():
        run = await session.get_one(Run, bad_run)
        run.verdict_reason = f"health checks failed: {NO_TITLE}"
    async with sessions() as session:  # the unread files did not stop this one
        refs = await find_evidence(session, incident(bad_run))
    assert [ref.native_id for ref in refs.failing][:2] == ["C", "U1"]


@pytest.mark.parametrize(
    ("reason", "known", "staged"),
    [
        (NO_TITLE, True, []),
        # The row does not say which versions, so nobody can say that these files are good.
        (NEW_SCHEMA, False, [("A", "staged by the run")]),
    ],
)
async def test_a_file_with_the_fault_is_never_said_to_be_read_well(
    sessions: async_sessionmaker[AsyncSession],
    reason: str,
    known: bool,
    staged: list[tuple[str, str]],
) -> None:
    """Of ten blank titles five went to failing/, and the rest to staged/ as good files."""
    bad_run = await _seed(sessions, InMemoryBlobStore())
    async with sessions() as session, session.begin():
        run = await session.get_one(Run, bad_run)
        run.verdict_reason = f"health checks failed: {reason}"
        run.stats = {"required_fields": {"expression.title": {"blank": 3, "total": 4}}}
        items = (await session.scalars(select(StagedItem).order_by(StagedItem.id))).all()
        for item, native in zip(items, ("A", "B", "good"), strict=True):
            item.run_id, item.native_id = bad_run, native
            item.document = _document("a title" if native == "good" else " ", "toy-1")
    async with sessions() as session:
        refs = await find_evidence(session, incident(bad_run), limit=1)
    assert [ref.native_id for ref in refs.failing] == (["A"] if known else [])
    assert [(ref.native_id, ref.note) for ref in refs.staged] == staged


@pytest.mark.parametrize("later", ["short", "no-files", "none-whole"])
async def test_the_last_good_files_are_those_of_a_whole_run_that_still_has_them(
    sessions: async_sessionmaker[AsyncSession], later: str
) -> None:
    """A run that got too little shows little, and an empty one nothing. The files of a
    published run go after some days: a short run's are better than none."""
    bad_run = await _seed(sessions, InMemoryBlobStore())
    short = {"short": {"why": "missing", "due": 30, "back": 1, "missing": []}}
    async with sessions() as session, session.begin():
        good, bad = (await session.scalars(select(Run).order_by(Run.id))).all()
        assert bad.id == bad_run
        if later == "none-whole":
            good.stats = short
        else:
            newer = Run(
                source_id=good.source_id,
                status=RunStatus.SUCCEEDED,
                verdict=RunVerdict.PUBLISHABLE,
                finished_at=NOW,
                stats=short if later == "short" else {},
            )
            session.add(newer)
            await session.flush()
            again = Run(source_id=good.source_id, status=bad.status, verdict=bad.verdict)
            again.stats, again.finished_at = bad.stats, NOW
            session.add(again)
            await session.flush()
            bad_run = again.id
            if later == "short":
                item = (
                    await session.scalars(select(StagedItem).where(StagedItem.run_id == bad.id))
                ).one()
                item.run_id = newer.id
    async with sessions() as session:
        refs = await find_evidence(session, incident(bad_run))
    assert [(ref.native_id, ref.note) for ref in refs.last_good] == [
        ("A", f"run {good.id}"),
        ("B", f"run {good.id}"),
    ]


async def test_the_builder_writes_a_bundle_and_removes_only_its_own(
    sessions: async_sessionmaker[AsyncSession], toy: RegisteredSource, tmp_path: Path
) -> None:
    blobs = InMemoryBlobStore()
    bad_run = await _seed(sessions, blobs)
    builder = BundleBuilder(tmp_path / "bundles", blobs, sessions=sessions)

    path = await builder.build(incident(bad_run), toy, name="20261215-abcdef-1", logs=["one"])

    manifest = json.loads((path / "incident.json").read_text())
    assert [e["native_id"] for e in manifest["evidence"]] == ["A", "C", "A", "B"]
    assert [e["failed_at"] for e in manifest["evidence"]] == ["parse", None, None, None]
    assert [e["reason"] for e in manifest["evidence"]] == ["KeyError", None, None, None]
    assert len(list((path / "evidence" / "failing").iterdir())) == 1
    assert len(list((path / "evidence" / "staged").iterdir())) == 1
    assert (path / "repo/src/lawc/collectors/toy_source/collector.py").is_file()
    assert (path / "evidence/logs.txt").read_text() == "one\n"

    with pytest.raises(BundleError, match="not a bundle"):
        builder.remove(tmp_path)
    builder.remove(path)
    assert not path.exists()


async def test_a_portals_key_is_in_no_file_of_a_bundle(
    sessions: async_sessionmaker[AsyncSession], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key = "MADE-UP-KEY-0123456789"
    monkeypatch.setenv("LAWC_UK_FCA_HANDBOOK_API_KEY", key)
    get_settings.cache_clear()
    package = tmp_path / "toy_source"
    shutil.copytree(TOY_DIR, package)
    toml = package / "source.toml"
    asked = 'accept = "application/json"'
    toml.write_text(
        toml.read_text().replace(asked, f'{asked}\nbearer_setting = "uk_fca_handbook_api_key"')
    )
    (package / ".env").write_text(f"LAWC_UK_FCA_HANDBOOK_API_KEY={key}\n")
    source = load_source_package(package)
    assert source.config.hosts["toy.example.test"].bearer_setting is not None
    blobs = InMemoryBlobStore()
    builder = BundleBuilder(tmp_path / "bundles", blobs, sessions=sessions)
    logs = [f"Authorization: Bearer {key}", f"LAWC_UK_FCA_HANDBOOK_API_KEY={key}"]

    path = await builder.build(incident(await _seed(sessions, blobs)), source, name="k", logs=logs)

    files = [file for file in path.rglob("*") if file.is_file()]
    assert any(b"bearer_setting" in file.read_bytes() for file in files), "the setting's name is"
    assert [file for file in files if b"MADE-UP" in file.read_bytes()] == []
    # And the gate that starts the agent's containers has no such setting to give them.
    assert PORTAL_KEYS.keys().isdisjoint(GateSettings.model_fields)


async def test_the_builder_checks_its_inputs(toy: RegisteredSource, tmp_path: Path) -> None:
    with pytest.raises(BundleError, match="absolute"):
        BundleBuilder(Path("relative"), InMemoryBlobStore())
    builder = BundleBuilder(tmp_path, InMemoryBlobStore())
    with pytest.raises(BundleError, match="invalid bundle name"):
        await builder.build(incident(), toy, name="../escape")
    path = await builder.build(incident(), toy, name="no-database")
    assert json.loads((path / "incident.json").read_text())["evidence"] == []

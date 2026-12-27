"""An act whose XHTML in one language is several files (W50).

CELLAR answers 300 to the XHTML request for such a language, and gives all its files in one
ZIP. The recorded ZIP is the Dutch text of Council Decision 2010/652/EU: the decision, then
the agreement it signs, and their images (trimmed to 2 of 29).
"""

import io
import json
import re
import tracemalloc
import zipfile
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from lawc.blobstore import InMemoryBlobStore
from lawc.collectors.base import (
    DocRef,
    FetchFailedError,
    NormalizedDocument,
    ParseError,
    RawSnapshot,
)
from lawc.collectors.eu_cellar import _xml, formex, xhtml
from lawc.collectors.eu_cellar.document import declared_schema, parse_document
from lawc.collectors.eu_cellar.sparql import ACTS_IN_FORCE
from lawc.collectors.registry import RegisteredSource, load_source_package
from lawc.db.models import Run, RunKind, RunStatus
from lawc.db.models.staging import StagedItem
from lawc.db.session import create_session_factory
from lawc.fetch import ManualClock
from lawc.pipeline.staging import StagingSink
from lawc.runs.cancel import cancel_run
from lawc.runs.replay import FixtureMeta
from lawc.runs.reuse import rerun_reusing
from lawc.runs.service import RunEnvironment, run_source

if TYPE_CHECKING:
    from tests.collectors.eu_cellar.conftest import Kit, MakeCollector

FIXTURES = Path(__file__).resolve().parents[3] / "src/lawc/collectors/eu_cellar/fixtures"
SCHEMAS = tuple(load_source_package(FIXTURES.parent).config.schema_versions)
CASE = "xhtml_zip_decision_with_agreement_nl"
WORK = "194b13aa-f23a-4a19-85b5-ef8a4c2e2902"
FMX, XHTML = "application/zip;mtype=fmx4", "application/xhtml+xml"
XHTML_ZIP = "application/zip;mtype=xhtml"
ISSUE = "L_2010283NL"
RECORDED = (FIXTURES / f"{CASE}.raw.zip").read_bytes()


def fixture_ref(**update_: object) -> DocRef:
    meta = FixtureMeta.model_validate_json((FIXTURES / f"{CASE}.meta.json").read_bytes())
    return meta.ref.model_copy(update=update_)


def parse(body: bytes) -> NormalizedDocument:
    raw = RawSnapshot.from_bytes(
        fixture_ref(),
        body,
        source_url=f"http://publications.europa.eu/resource/cellar/{WORK}.0014.02/zip",
        retrieved_at=datetime(2026, 12, 27, tzinfo=UTC),
    )
    return parse_document(raw, schema_versions=SCHEMAS)


def page(*lines: str, title: str | None = None, language: str = "NL") -> str:
    """A page as CELLAR's converter of 2012 wrote it: a header table, then paragraphs."""
    titled = f'<p class="doc-ti">{title}</p>' if title else ""
    text = "".join(f'<p class="normal">{line}</p>' for line in lines)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML//EN" "xhtml-strict.dtd">\n'
        '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>x</title></head><body>'
        f'<table><tr><td><p class="hd-lg">{language}</p></td></tr></table>'
        f'<hr class="separator"/>{titled}{text}</body></html>'
    )


def zipped(*members: tuple[str, str | bytes], compression: int = zipfile.ZIP_DEFLATED) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression) as archive:
        for name, data in members:
            archive.writestr(name, data)
    return buffer.getvalue()


def html(place: str, issue: str = ISSUE) -> str:
    return f"{issue}.{place}.doc.html"


ACT = (html("01001101"), page("Besluit."))
TREATY = (html("01001201"), page("Tekst.", title="OVEREENKOMST"))


def texts(body: bytes) -> list[tuple[str, str | None, str]]:
    return [(p.path, p.heading, p.text) for p in parse(body).provisions]


# --- fetch -------------------------------------------------------------------------- #


async def test_several_xhtml_files_are_asked_for_once_more_as_one_zip(
    online: "MakeCollector", kit: "type[Kit]", pin_now: Callable[[datetime], None]
) -> None:
    api = kit.Api(files={(WORK, "NLD", "xhtml-zip"): RECORDED})
    ref = fixture_ref()
    async with online(api) as collector:
        raw = await collector.fetch(ref)
    asked = [r for r in api.requests if r.url.path == f"/resource/cellar/{WORK}"]
    assert [r.headers["accept"] for r in asked] == [XHTML, XHTML_ZIP]
    assert {r.headers["accept-language"] for r in asked} == {"nld"}
    assert raw.body == RECORDED
    assert raw.source_url.endswith("/zip")
    assert raw.ref == ref  # as discovery made it, so a rerun matches the stored file (W48)
    assert collector.parse(raw).expression.source_format == "xhtml"


async def test_the_fallback_from_formex_takes_the_zip_too(
    online: "MakeCollector", kit: "type[Kit]", pin_now: Callable[[datetime], None]
) -> None:
    api = kit.Api(files={(WORK, "NLD", "xhtml-zip"): RECORDED})
    hints = {**fixture_ref().hints, "format": "fmx4", "formats": ["fmx4", "xhtml"]}
    async with online(api) as collector:
        raw = await collector.fetch(fixture_ref(accept=FMX, hints=hints))
    asked = [r for r in api.requests if r.url.path == f"/resource/cellar/{WORK}"]
    assert [r.headers["accept"] for r in asked] == [FMX, XHTML, XHTML_ZIP]
    assert (raw.ref.accept, raw.ref.hints["format"]) == (XHTML, "xhtml")


@pytest.mark.parametrize("status", [300, 404, 406])
async def test_a_zip_request_that_fails_is_a_failed_fetch_and_is_not_repeated(
    status: int,
    online: "MakeCollector",
    kit: "type[Kit]",
    pin_now: Callable[[datetime], None],
) -> None:
    api = kit.Api(
        files={(WORK, "NLD", "xhtml-zip"): RECORDED}, statuses={(WORK, XHTML_ZIP): status}
    )
    async with online(api) as collector:
        with pytest.raises(FetchFailedError) as caught:
            await collector.fetch(fixture_ref())
    assert caught.value.result.status == status
    assert [r.headers["accept"] for r in api.requests] == [XHTML, XHTML_ZIP]


@pytest.mark.parametrize("status", [404, 406])
async def test_only_a_300_to_the_xhtml_request_asks_for_the_zip(
    status: int,
    online: "MakeCollector",
    kit: "type[Kit]",
    pin_now: Callable[[datetime], None],
) -> None:
    api = kit.Api(files={(WORK, "NLD", "xhtml-zip"): RECORDED}, statuses={(WORK, XHTML): status})
    async with online(api) as collector:
        with pytest.raises(FetchFailedError) as caught:
            await collector.fetch(fixture_ref())
    assert caught.value.result.status == status
    assert [r.headers["accept"] for r in api.requests] == [XHTML]


async def test_a_300_to_the_formex_request_asks_for_nothing_more(
    online: "MakeCollector", kit: "type[Kit]", pin_now: Callable[[datetime], None]
) -> None:
    api = kit.Api(statuses={(WORK, FMX): 300})
    hints = {**fixture_ref().hints, "format": "fmx4", "formats": ["fmx4", "xhtml"]}
    async with online(api) as collector:
        with pytest.raises(FetchFailedError):
            await collector.fetch(fixture_ref(accept=FMX, hints=hints))
    assert [r.headers["accept"] for r in api.requests] == [FMX]


# --- reading the files in order ------------------------------------------------------ #


def test_the_recorded_zip_gives_the_act_and_then_the_agreement() -> None:
    document = parse(RECORDED)
    act, agreement = document.provisions
    assert document.expression.schema_version == declared_schema(RECORDED) == "xhtml"
    assert document.expression.metadata["format"] == "xhtml"
    assert (act.path, act.heading) == ("txt", None)
    assert act.text.startswith("BESLUIT VAN DE RAAD\nvan 11 maart 2010")
    assert act.text.endswith("J. BLANCO")
    assert agreement.path == "doc_1"
    assert agreement.heading is not None
    assert agreement.heading.startswith("SAMENWERKINGSOVEREENKOMST inzake satellietnavigatie")
    assert agreement.text.startswith("DE EUROPESE UNIE, hierna")
    assert "Publicatieblad van de Europese Unie\n29.10.2010" not in agreement.text
    assert "L 283/12" not in agreement.text


def test_the_names_give_the_order_and_the_zips_own_order_does_not_count() -> None:
    annex = (html("01001801"), page("Lijst.", title="BIJLAGE II"))
    protocol = (html("01001702"), page("Regels.", title="PROTOCOL"))
    expected = [
        ("txt", None, "Besluit."),
        ("doc_1", "OVEREENKOMST", "Tekst."),
        ("doc_2", "PROTOCOL", "Regels."),
        ("anx_II", "BIJLAGE II", "Lijst."),
    ]
    assert texts(zipped(annex, TREATY, protocol, ACT)) == expected
    assert texts(zipped(ACT, TREATY, protocol, annex)) == expected


def test_the_documents_of_a_page_are_counted_on_across_files() -> None:
    two = (
        '<html xmlns="http://www.w3.org/1999/xhtml"><body>'
        '<div class="eli-container"><p class="oj-doc-ti">PROTOCOL A</p><p>a</p></div>'
        '<div class="eli-container"><p class="oj-doc-ti">PROTOCOL B</p><p>b</p></div>'
        "</body></html>"
    )
    body = zipped(ACT, (html("01001201"), two), (html("01001301"), page("c", title="SLOTAKTE")))
    assert texts(body) == [
        ("txt", None, "Besluit."),
        ("doc_1", "PROTOCOL A", "a"),
        ("doc_2", "PROTOCOL B", "b"),
        ("doc_3", "SLOTAKTE", "c"),
    ]


@pytest.mark.parametrize(
    ("members", "message"),
    [
        ([ACT, ("bijlage.html", page("x"))], r"order of its files .*bijlage\.html"),
        ([ACT, (html("0100120"), page("x"))], r"order of its files .*0100120"),
        ([ACT, (html("01001201") + ".html", page("x"))], r"order of its files .*\.html\.html"),
        ([ACT, (html("01001201", "L_2010284NL"), page("x"))], "files of 2 issues"),
        ([ACT, ("oj.css", "p {}")], r"\.css file, neither HTML nor an image: oj\.css"),
        ([ACT, ("README", "x")], "file without a type, neither HTML nor an image: README"),
        ([ACT, (html("01001201"), page("x", language="EN"))], "several languages: EN, NL"),
    ],
)
def test_a_zip_that_could_lose_or_misplace_text_is_refused(
    members: list[tuple[str, str]], message: str
) -> None:
    body = zipped(*members)
    with pytest.raises(ParseError, match=message):
        parse(body)
    assert declared_schema(body) == "xhtml"


IMAGE_ONLY = page('<img src="L_2010283NL.01001601.tif.jpg" alt="Image"/>')


@pytest.mark.parametrize(
    "members",
    [
        [(ACT[0], IMAGE_ONLY), TREATY],  # else the agreement stands without its act
        [ACT, (TREATY[0], IMAGE_ONLY), (html("01001301"), page("Regels.", title="PROTOCOL"))],
    ],
    ids=["the act", "a later document"],
)
def test_a_file_that_gives_no_text_is_refused_and_named(members: list[tuple[str, str]]) -> None:
    empty = next(name for name, data in members if data == IMAGE_ONLY)
    with pytest.raises(ParseError, match=f"no text in its file {re.escape(empty)}"):
        parse(zipped(*members))


def test_the_older_title_class_makes_a_heading_only_on_a_page_without_containers() -> None:
    """Pages with containers have titles of their own class; a `doc-ti` there stays text."""
    contained = (
        '<html xmlns="http://www.w3.org/1999/xhtml"><body><div class="eli-container">'
        '<p class="doc-ti">PROTOCOL</p><p>Regels.</p></div></body></html>'
    )
    assert texts(zipped(ACT, (TREATY[0], contained)))[1] == ("doc_1", None, "PROTOCOL\nRegels.")


def test_two_files_of_one_name_are_refused() -> None:
    """`zipfile` reads the last one only: the other's text would be lost."""
    with pytest.warns(UserWarning, match="Duplicate name"):
        body = zipped(ACT, TREATY, (TREATY[0], page("Andere tekst.")))
    with pytest.raises(ParseError, match=r"two files named L_2010283NL\.01001201\.doc\.html"):
        parse(body)


def test_images_are_not_read_whatever_their_size() -> None:
    image = bytes(formex.MIN_RATIO_SIZE + 1)  # deflates over 100 times
    body = zipped(ACT, (f"{ISSUE}.01001601.tif.jpg", image), (f"{ISSUE}.01001602.TIF", image))
    assert texts(body) == [("txt", None, "Besluit.")]


def test_a_zip_with_xml_is_still_read_as_formex() -> None:
    body = zipped(ACT, ("X.doc.fmx.xml", "<DOC/>"))
    with pytest.raises(ParseError, match="no Formex document"):
        parse(body)
    assert declared_schema(body) is None


# --- bounds: each one of the Formex ZIP's holds for the HTML members ----------------- #


def test_too_many_members_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(formex, "MAX_MEMBERS", 1)
    with pytest.raises(ParseError, match="the XHTML ZIP holds 2 members, more than 1"):
        parse(zipped(ACT, TREATY))


def test_a_member_over_the_size_bound_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(formex, "MAX_MEMBER_SIZE", 10)
    with pytest.raises(ParseError, match=r"the XHTML ZIP member .* bytes, more than 10"):
        parse(zipped(ACT, TREATY))


def test_all_the_html_together_has_the_bound_of_one_page(monkeypatch: pytest.MonkeyPatch) -> None:
    total = sum(len(data.encode()) for _, data in (ACT, TREATY))
    image = (f"{ISSUE}.01001601.tif.jpg", bytes(5000))  # never read, so never counted
    monkeypatch.setattr(xhtml, "MAX_BYTES", total)
    assert len(texts(zipped(ACT, TREATY, image))) == 2
    monkeypatch.setattr(xhtml, "MAX_BYTES", total - 1)
    with pytest.raises(ParseError, match=r"the XHTML ZIP unpacks to [\d,]+ bytes of HTML"):
        parse(zipped(ACT, TREATY, image))


def test_a_member_that_expands_like_a_zip_bomb_is_refused() -> None:
    bomb = page(" " * (2 * formex.MIN_RATIO_SIZE))
    with pytest.raises(ParseError, match=r"the XHTML ZIP member .*01001201\.doc\.html expands"):
        parse(zipped(ACT, (html("01001201"), bomb)))


def test_a_member_neither_stored_nor_deflated_is_refused() -> None:
    with pytest.raises(ParseError, match=r"the XHTML ZIP member .* compressed with method 12"):
        parse(zipped(ACT, TREATY, compression=zipfile.ZIP_BZIP2))


def test_the_element_bound_covers_all_the_files(monkeypatch: pytest.MonkeyPatch) -> None:
    body = zipped(ACT, TREATY)
    largest = max(_xml.count_elements(data.encode()) for _, data in (ACT, TREATY))
    monkeypatch.setattr(_xml, "MAX_ELEMENTS", largest)  # each file is within it
    with pytest.raises(ParseError, match=r"the XHTML ZIP holds about \d+ elements"):
        parse(body)


def test_a_member_that_lies_about_its_size_does_not_fill_the_memory() -> None:
    """Its headers say 1,000 bytes; it holds 32 MiB."""
    name = html("01001201")
    body = bytearray(zipped(ACT, (name, page(" " * formex.MAX_MEMBER_SIZE))))
    size = zipfile.ZipFile(io.BytesIO(bytes(body))).getinfo(name).file_size.to_bytes(4, "little")
    assert body.count(size) == 2  # the local header and the central directory
    lying = bytes(body).replace(size, (1000).to_bytes(4, "little"))
    tracemalloc.start()
    try:
        with pytest.raises(ParseError, match=r"01001201\.doc\.html cannot be read"):
            parse(lying)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 4 * 1024 * 1024, f"peak {peak} bytes"


def test_an_entity_in_a_file_is_refused() -> None:
    hostile = page("x").replace('"xhtml-strict.dtd">', '"xhtml-strict.dtd" [<!ENTITY a "b">]>')
    with pytest.raises(ParseError, match="declares an ENTITY"):
        parse(zipped(ACT, (html("01001201"), hostile)))


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-16-be"])
@pytest.mark.parametrize("kind", ["an XHTML ZIP", "a Formex ZIP"])
def test_an_entity_cannot_hide_in_another_encoding(kind: str, encoding: str) -> None:
    """The checks read bytes and the parser reads characters: in UTF-16, which the parser
    recognises by itself, `<!ENTITY` has other bytes and its entity would be expanded."""
    if kind == "an XHTML ZIP":
        hostile = '<!DOCTYPE html [<!ENTITY a "expanded">]><html><body><p>&a;</p></body></html>'
        body = zipped(ACT, (html("01001201"), hostile.encode(encoding)))
    else:
        hostile = '<!DOCTYPE ACT [<!ENTITY a "expanded">]><ACT><P>&a;</P></ACT>'
        body = zipped(("X.xml", hostile.encode(encoding)))
    with pytest.raises(ParseError, match="holds a NUL byte"):
        parse(body)


# --- a stored ZIP: re-parse and reuse ------------------------------------------------ #


def test_a_stored_zip_of_html_is_given_the_xhtml_reference(eu_cellar: RegisteredSource) -> None:
    ref = fixture_ref(accept=FMX, hints={**fixture_ref().hints, "format": "fmx4"})
    stored: Any = eu_cellar.create()
    assert stored.stored_snapshot_ref(ref, RECORDED) == fixture_ref()


async def test_a_rerun_reads_the_stored_zip_and_asks_cellar_for_no_file(
    fresh_database_url: str,
    kit: "type[Kit]",
    eu_cellar: RegisteredSource,
    pin_now: Callable[[datetime], None],
) -> None:
    """W48's reuse, through the real discovery: the acts-in-force route, Dutch only. The
    first run is one stopped halfway and then cancelled (`lawc runs cancel`)."""
    today = date(2026, 12, 11)
    metadata: Any = {**json.loads(fixture_ref().model_dump_json())["hints"]["metadata"]}
    metadata["format"] = ["NLD|xhtml"]
    work = {"type": "uri", "value": f"{kit.cellar}{WORK}"}
    rows = [
        {"work": work, "k": {"type": "literal", "value": k}, "v": {"type": "literal", "value": v}}
        for k, values in metadata.items()
        for v in values
    ]
    api = kit.Api(
        rows=rows,
        scoped={(ACTS_IN_FORCE.where(today, today), kit.first): kit.sweep_rows([WORK])},
        files={(WORK, "NLD", "xhtml-zip"): RECORDED},
    )
    engine = create_async_engine(fresh_database_url, poolclass=NullPool)
    try:
        env = RunEnvironment(
            engine=engine,
            session_factory=create_session_factory(engine),
            blobstore=InMemoryBlobStore(),
            transport=api.transport(),
            clock=ManualClock(),
        )
        route = "sparql-acts-in-force"
        dead = await run_source(
            env,
            eu_cellar,
            kind=RunKind.BACKFILL,
            window=(today, today),
            route=route,
            sink=StagingSink(env.session_factory),
        )
        async with env.session_factory.begin() as session:
            await session.execute(
                update(Run)
                .where(Run.id == dead.run_id)
                .values(status=RunStatus.RUNNING, finished_at=None, stats={})
            )
        await cancel_run(engine, env.session_factory, dead.run_id, reason="stopped by hand")
        api.requests.clear()
        outcome, stats = await rerun_reusing(
            env, eu_cellar, dead.run_id, window=(today, today), route=route
        )
        assert (stats["reused"], stats["fetched"]) == (1, {})
        assert not [path for path in api.paths() if path.startswith("/resource/cellar/")]
        async with env.session_factory() as session:
            [staged] = await session.scalars(
                select(StagedItem).where(StagedItem.run_id == outcome.run.run_id)
            )
        assert staged.document is not None
        assert staged.document["expression"]["source_format"] == "xhtml"
        assert [p["path"] for p in staged.document["provisions"]] == ["txt", "doc_1"]
    finally:
        await engine.dispose()

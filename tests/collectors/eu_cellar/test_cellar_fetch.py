"""`fetch`: content negotiation for a format and a language, and the XHTML fallback."""

import json
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from lawc.collectors.base import DocRef
from lawc.fetch import PriorSnapshot

if TYPE_CHECKING:
    from tests.collectors.eu_cellar.conftest import Kit, MakeCollector

NOTICE = "642e787c-f503-11f1-a9c0-01aa75ed71a1"
FMX = "application/zip;mtype=fmx4"
FIXTURES = Path(__file__).resolve().parents[3] / "src/lawc/collectors/eu_cellar/fixtures"
METADATA = json.loads((FIXTURES / "oj_c_notice_en.meta.json").read_text(encoding="utf-8"))["ref"][
    "hints"
]["metadata"]


def ref(
    language: str = "en", code: str = "ENG", formats: tuple[str, ...] = ("fmx4", "xhtml")
) -> DocRef:
    return DocRef(
        native_id=NOTICE,
        url=f"https://publications.europa.eu/resource/cellar/{NOTICE}",
        language=language,
        expression_native_id=f"{NOTICE}.{language}",
        accept=FMX if formats[0] == "fmx4" else "application/xhtml+xml",
        hints={
            "cellar_id": NOTICE,
            "class": "official-journal-act",
            "language_code": code,
            "format": formats[0],
            "formats": list(formats),
            "metadata": METADATA,
        },
    )


async def test_fetch_negotiates_format_and_language_and_follows_the_303(
    online: "MakeCollector", kit: "type[Kit]", pin_now: Callable[[datetime], None]
) -> None:
    body = (kit.fixtures / "oj_c_notice_nl.raw.zip").read_bytes()
    api = kit.Api(files={(NOTICE, "NLD", "fmx4"): body})
    async with online(api) as collector:
        raw = await collector.fetch(ref("nl", "NLD"))
    assert raw.body == body
    assert raw.source_url == f"http://publications.europa.eu/resource/cellar/{NOTICE}.0018.02/zip"
    first = api.requests[0]
    assert first.headers["accept"] == FMX
    assert first.headers["accept-language"] == "nld"
    assert raw.ref.hints["format"] == "fmx4"


async def test_without_formex_the_language_falls_back_to_xhtml(
    online: "MakeCollector", kit: "type[Kit]", pin_now: Callable[[datetime], None]
) -> None:
    body = (kit.fixtures / "oj_c_notice_xhtml.raw.xhtml").read_bytes()
    api = kit.Api(files={(NOTICE, "ENG", "xhtml"): body})
    async with online(api) as collector:
        raw = await collector.fetch(ref())
    assert raw.body == body
    negotiated = [r for r in api.requests if r.url.path == f"/resource/cellar/{NOTICE}"]
    assert [r.headers["accept"] for r in negotiated] == [FMX, "application/xhtml+xml"]
    assert raw.ref.hints["format"] == "xhtml"
    assert raw.ref.accept == "application/xhtml+xml"
    assert collector.parse(raw).expression.source_format == "xhtml"


async def test_no_fallback_when_the_language_lists_formex_only(
    online: "MakeCollector", kit: "type[Kit]", pin_now: Callable[[datetime], None]
) -> None:
    from lawc.collectors.base import FetchFailedError

    api = kit.Api()
    async with online(api) as collector:
        try:
            await collector.fetch(ref(formats=("fmx4",)))
        except FetchFailedError as error:
            assert error.result.status == 406
        else:  # pragma: no cover - the assertion below explains the failure
            raise AssertionError("a missing Formex must fail when no XHTML is listed")
    assert len(api.requests) == 1


class _RememberingState:
    """A fetch state that would answer every URL with stored validators."""

    def __init__(self) -> None:
        self.asked: list[str] = []

    async def prior(self, url: str) -> PriorSnapshot | None:
        self.asked.append(url)
        return PriorSnapshot(sha256="0" * 64, etag='"another-language"')

    async def record(self, result: object) -> None:
        return None


async def test_content_negotiation_is_never_conditional(
    online: "MakeCollector", kit: "type[Kit]", pin_now: Callable[[datetime], None]
) -> None:
    """One URL serves four languages: a stored ETag of one must never answer for another."""
    body = (kit.fixtures / "oj_c_notice_en.raw.zip").read_bytes()
    api = kit.Api(files={(NOTICE, "ENG", "fmx4"): body})
    state = _RememberingState()
    async with online(api, state) as collector:
        raw = await collector.fetch(ref())
    assert raw.body == body
    assert state.asked == []
    assert not [r for r in api.requests if "if-none-match" in r.headers]

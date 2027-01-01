"""Diffs between the versions valid on two dates: structured, plus a redline (W14)."""

import asyncio
import gc
import json
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from lawc.db.repository import ProvisionText

if TYPE_CHECKING:
    from tests.api.routes.conftest import ExpectProblem, Seeder

REGULATION = ("regulation_v0", "regulation_v1", "regulation_latest")

# Three articles, then a new article 2 inserted: the old 2 and 3 move to 3 and 4.
BEFORE = (
    ("1", "Toepassing", "Deze wet is van toepassing op huurovereenkomsten."),
    ("2", "Vorm", "De overeenkomst wordt schriftelijk aangegaan."),
    ("3", "Opzegging", "Opzegging geschiedt met een termijn van een maand."),
)
AFTER = (
    BEFORE[0],
    ("2", "Melding", "De verhuurder meldt de overeenkomst bij de gemeente."),
    ("3", *BEFORE[1][1:]),
    ("4", *BEFORE[2][1:]),
)


async def test_a_diff_of_real_versions_shows_the_modified_article_with_a_redline(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    await seed.golden("nl_bwb", *REGULATION)
    work_id = await seed.work_id("BWBR0039792")
    response = client.get(
        f"/v1/works/{work_id}/diff",
        params={"from": "2026-12-04", "to": "2026-12-05"},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["language"] == "nl"
    assert body["from"]["as_of"] == "2026-12-04"
    assert body["from"]["version"]["native_id"] == "BWBR0039792_2026-08-11_1"
    assert body["to"]["version"]["native_id"] == "BWBR0039792_2026-12-05_0"
    assert body["to"]["version"]["provenance"]["source"] == "nl_bwb"
    assert body["summary"] == {
        "added": 0,
        "removed": 0,
        "modified": 1,
        "renumbered": 0,
        "unchanged": 7,
    }
    [change] = body["changes"]
    assert change["kind"] == "modified"
    assert change["path"] == change["previous_path"] == "/Artikel1"
    assert change["number"] == change["previous_number"] == "1"
    assert "afdeling operaties 2" in change["previous_text"]
    assert "afdeling opsporing" in change["text"]
    assert change["similarity"] is None
    redline = change["redline_html"]
    assert redline.startswith("1 Begripsomschrijving\n")
    assert "<del>operaties 2</del><ins>opsporing</ins>" in redline
    assert body["unapplied_effects"] == []


async def test_a_diff_of_a_renumbered_article_shows_renumbered(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    """W14 criterion 4. Synthetic (no golden fixture renumbers): inserting a new article
    2 moves the old articles 2 and 3, text unchanged, to 3 and 4. The diff says
    `renumbered` for both, not a removal plus an addition, and agrees with the feed."""
    await seed.toy(
        {"native_id": "RENUM", "version": "RENUM@1", "valid_from": "2026-01-01", "articles": BEFORE}
    )
    await seed.toy(
        {"native_id": "RENUM", "version": "RENUM@2", "valid_from": "2026-07-01", "articles": AFTER}
    )
    work_id = await seed.work_id("RENUM")
    response = client.get(
        f"/v1/works/{work_id}/diff",
        params={"from": "2026-03-01", "to": "2026-08-01"},
        headers=headers,
    )
    assert response.status_code == 200, response.text
    body = response.json()
    kinds = [(c["kind"], c["previous_path"], c["path"], c["similarity"]) for c in body["changes"]]
    assert kinds == [
        ("added", None, "art2", None),
        ("renumbered", "art2", "art3", 1.0),
        ("renumbered", "art3", "art4", 1.0),
    ]
    assert body["summary"] == {
        "added": 1,
        "removed": 0,
        "modified": 0,
        "renumbered": 2,
        "unchanged": 1,
    }
    moved = body["changes"][1]
    assert (moved["previous_number"], moved["number"]) == ("2", "3")
    assert moved["text"] == moved["previous_text"]
    assert moved["redline_html"].startswith("<del>2</del><ins>3</ins> Vorm\n")
    added = body["changes"][0]
    assert added["previous_text"] is None
    assert added["redline_html"].startswith("<ins>")

    feed = client.get("/v1/changes", params={"work": work_id}, headers=headers).json()["data"]
    renumbered = [
        (e["provision"]["previous_path"], e["provision"]["path"])
        for e in feed
        if e["kind"] == "renumbered"
    ]
    assert renumbered == [("art2", "art3"), ("art3", "art4")]


async def test_the_redline_escapes_source_text(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    """Source text is third-party content: nothing in it may become markup."""
    hostile = "<script>alert(\"x\")</script> & <img src=x onerror='y'>"
    await seed.toy(
        {
            "native_id": "XSS",
            "version": "XSS@1",
            "valid_from": "2026-01-01",
            "articles": (("1", "<b>Kop</b>", "Gewone tekst."),),
        }
    )
    await seed.toy(
        {
            "native_id": "XSS",
            "version": "XSS@2",
            "valid_from": "2026-07-01",
            "articles": (("1", "<b>Kop</b>", f"Gewone tekst. {hostile}"),),
        }
    )
    work_id = await seed.work_id("XSS")
    body = client.get(
        f"/v1/works/{work_id}/diff", params={"from": "2026-01-01"}, headers=headers
    ).json()
    [change] = body["changes"]
    redline: str = change["redline_html"]
    assert change["text"].endswith(hostile)  # the JSON text itself is unchanged
    without_tags = redline.replace("<ins>", "").replace("</ins>", "")
    without_tags = without_tags.replace("<del>", "").replace("</del>", "")
    assert "<" not in without_tags and ">" not in without_tags
    assert "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt;" in redline
    assert "&amp;" in redline and "onerror=&#x27;y&#x27;" in redline
    assert redline.startswith("1 &lt;b&gt;Kop&lt;/b&gt;\n")


async def test_diff_parameters_are_checked(
    client: TestClient, headers: dict[str, str], seed: "Seeder", expect_problem: "ExpectProblem"
) -> None:
    await seed.golden("nl_bwb", *REGULATION)
    work_id = await seed.work_id("BWBR0039792")
    url = f"/v1/works/{work_id}/diff"

    def get(**params: Any) -> Any:
        return client.get(url, params=params, headers=headers)

    body = expect_problem(get(**{"from": "2026-12-05", "to": "2026-12-04"}), 422, "invalid-request")
    assert body["errors"][0]["location"] == "query.from"
    expect_problem(get(), 422, "invalid-request")
    expect_problem(get(**{"from": "yesterday"}), 422, "invalid-request")
    early = expect_problem(get(**{"from": "2026-01-01"}), 404, "no-version-on-date")
    assert "2026-01-01" in early["detail"]
    same = get(**{"from": "2026-12-05", "to": "2026-12-14"}).json()
    assert same["changes"] == []
    assert same["from"]["version"]["id"] == same["to"]["version"]["id"]
    assert same["to"]["as_of"] == "2026-12-14"
    default_to = get(**{"from": "2026-12-04"}).json()
    assert default_to["to"]["as_of"] == "2026-12-14"  # today in Amsterdam
    assert len(default_to["changes"]) == 1


async def test_a_removed_provision_comes_last_and_a_diff_needs_both_versions(
    client: TestClient, headers: dict[str, str], seed: "Seeder", expect_problem: "ExpectProblem"
) -> None:
    await seed.toy(
        {"native_id": "CUT", "version": "CUT@1", "articles": BEFORE, "valid_to": "2027-01-01"}
    )
    await seed.toy(
        {
            "native_id": "CUT",
            "version": "CUT@2",
            "valid_from": "2026-07-01",
            "valid_to": "2027-01-01",
            "articles": (BEFORE[0], BEFORE[2]),
        }
    )
    work_id = await seed.work_id("CUT")
    url = f"/v1/works/{work_id}/diff"
    body = client.get(
        url, params={"from": "2026-03-01", "to": "2026-08-01", "lang": "NL"}, headers=headers
    ).json()
    assert body["language"] == "nl"
    [removed] = body["changes"]
    assert (removed["kind"], removed["path"], removed["previous_path"]) == ("removed", None, "art2")
    assert removed["text"] is None and removed["previous_text"] == BEFORE[1][2]
    assert removed["redline_html"] == f"<del>2 Vorm\n{BEFORE[1][2]}</del>"
    # Both versions end on 2027-01-01 (exclusive): nothing is valid on that day.
    late = client.get(url, params={"from": "2026-03-01", "to": "2027-01-01"}, headers=headers)
    body = expect_problem(late, 404, "no-version-on-date")
    assert "2027-01-01" in body["detail"]


async def test_without_lang_a_diff_compares_a_language_present_on_both_dates(
    client: TestClient, headers: dict[str, str], seed: "Seeder", expect_problem: "ExpectProblem"
) -> None:
    """English is preferred, but this work has no English version on `from`: the diff
    compares Dutch, which both dates have, rather than answering a 404."""
    articles = (("1", None, "De huur eindigt."),)
    await seed.toy(
        {"native_id": "BOTH", "language": "nl", "version": "BOTH@nl", "articles": articles},
        {
            "native_id": "BOTH",
            "language": "en",
            "version": "BOTH@en",
            "valid_from": "2026-07-01",
            "title": "Act BOTH",
        },
    )
    await seed.toy(
        {
            "native_id": "BOTH",
            "language": "nl",
            "version": "BOTH@nl2",
            "valid_from": "2026-07-01",
            "articles": (("1", None, "De pacht eindigt."),),
        }
    )
    work_id = await seed.work_id("BOTH")
    url = f"/v1/works/{work_id}/diff"
    dates = {"from": "2026-03-01", "to": "2026-08-01"}
    response = client.get(url, params=dates, headers=headers)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["language"] == "nl"
    [change] = body["changes"]
    assert change["redline_html"] == "1\nDe <del>huur</del><ins>pacht</ins> eindigt."
    # Asked for, English still needs a version on both dates.
    english = client.get(url, params={**dates, "lang": "en"}, headers=headers)
    assert "2026-03-01" in expect_problem(english, 404, "no-version-on-date")["detail"]


async def test_no_language_on_both_dates_is_a_404_for_the_date_without_it(
    client: TestClient, headers: dict[str, str], seed: "Seeder", expect_problem: "ExpectProblem"
) -> None:
    await seed.toy(
        {"native_id": "SWAP", "language": "nl", "version": "SWAP@nl", "valid_to": "2026-07-01"},
        {"native_id": "SWAP", "language": "en", "version": "SWAP@en", "valid_from": "2026-07-01"},
    )
    work_id = await seed.work_id("SWAP")
    response = client.get(
        f"/v1/works/{work_id}/diff",
        params={"from": "2026-03-01", "to": "2026-08-01"},
        headers=headers,
    )
    body = expect_problem(response, 404, "no-version-on-date")
    assert "in 'en' valid on 2026-03-01" in body["detail"]
    # Neither date has a version: the 404 names `from`.
    before = client.get(
        f"/v1/works/{work_id}/diff",
        params={"from": "2020-01-01", "to": "2020-02-01"},
        headers=headers,
    )
    assert "valid on 2020-01-01" in expect_problem(before, 404, "no-version-on-date")["detail"]


# --- redlines ---------------------------------------------------------------------- #


def test_a_redline_marks_only_the_changed_words() -> None:
    """A changed, inserted or deleted word is marked alone, and a space or line break
    that changed is marked too, though spaces are not tokens of their own."""
    from lawc.api.routes.works import redline_html

    assert redline_html("de huur eindigt", "de pacht eindigt") == (
        "de <del>huur</del><ins>pacht</ins> eindigt"
    )
    assert redline_html("de huur eindigt", "de huur nu eindigt") == "de huur<ins> nu</ins> eindigt"
    assert redline_html("de huur nu eindigt", "de huur eindigt") == "de huur<del> nu</del> eindigt"
    assert redline_html("de huur\neindigt", "de huur eindigt") == (
        "de huur<del>\n</del><ins> </ins>eindigt"
    )
    assert redline_html("", "<b>") == "<ins>&lt;b&gt;</ins>"
    assert redline_html("a & b", "") == "<del>a &amp; b</del>"


def _provisions(*items: tuple[str, str]) -> list[ProvisionText]:
    """Provisions at (path, text), in this order, with no number or heading."""
    return [
        ProvisionText(
            expression_id=1,
            provision_id=ordinal,
            provision_version_id=ordinal,
            path=path,
            ordinal=ordinal,
            language="nl",
            number=None,
            heading=None,
            text=text,
            text_sha256="",
        )
        for ordinal, (path, text) in enumerate(items)
    ]


def _words(prefix: str, count: int) -> str:
    """`count` distinct words, separated by spaces and, every tenth, a line break."""
    return "".join(f"{prefix}{n}" + ("\n" if n % 10 == 9 else " ") for n in range(count)).strip()


def test_a_provision_over_the_token_cap_gets_a_coarse_redline_and_spaces_do_not_count() -> None:
    """Per side, up to REDLINE_MAX_TOKENS words or punctuation runs are matched word by
    word; the spaces between them are not counted. One more token on either side and that
    provision's redline is coarse, while the rest of the diff stays fine."""
    from lawc.api.routes.works import REDLINE_MAX_TOKENS, diff_changes

    at_cap = _words("w", REDLINE_MAX_TOKENS)  # and REDLINE_MAX_TOKENS - 1 separators
    over_cap = _words("w", REDLINE_MAX_TOKENS + 1)
    result = diff_changes(
        _provisions(("a", at_cap), ("b", at_cap), ("c", "de huur eindigt")),
        _provisions(
            ("a", at_cap.replace("w7 ", "x7 ")),
            ("b", over_cap.replace("w7 ", "x7 ")),
            ("c", "de pacht eindigt"),
        ),
    )
    assert result.redline == "fine"
    fine, coarse, short = result.changes
    assert fine.redline == "fine" and short.redline == "fine"
    assert "<del>w7</del><ins>x7</ins>" in fine.redline_html
    assert fine.redline_html.count("<del>") == 1
    assert coarse.redline == "coarse"
    assert coarse.redline_html == f"<del>{at_cap}</del><ins>{coarse.text}</ins>"
    assert short.redline_html == "de <del>huur</del><ins>pacht</ins> eindigt"


def test_a_diff_past_its_token_budget_is_coarse_throughout() -> None:
    """Past DIFF_MAX_TOKENS in the provisions that differ, every redline is coarse and the
    similarity pass is skipped, so a provision that moved and changed is removed plus
    added. Under the budget, the same moved provision is `renumbered`."""
    from lawc.api.routes.works import DIFF_MAX_TOKENS, REDLINE_MAX_TOKENS, diff_changes

    size = REDLINE_MAX_TOKENS // 2
    count = DIFF_MAX_TOKENS // (2 * size)  # this many modified provisions fill the budget

    def diff(modified: int) -> Any:
        texts = [_words(f"p{n}w", size) for n in range(modified)]
        moved = "Een bepaling die verhuist en daarbij een woord verliest, en nog wat meer."
        return diff_changes(
            _provisions(*((f"art{n}", text) for n, text in enumerate(texts)), ("old", moved)),
            _provisions(
                *((f"art{n}", text.replace("w3 ", "x3 ")) for n, text in enumerate(texts)),
                ("new", moved.replace("woord ", "")),
            ),
        )

    under = diff(count - 1)
    assert under.redline == "fine"
    assert {change.redline for change in under.changes} == {"fine"}
    assert under.summary.renumbered == 1 and under.summary.modified == count - 1
    over = diff(count + 1)
    assert over.redline == "coarse"
    assert {change.redline for change in over.changes} == {"coarse"}
    first = over.changes[0]
    assert first.redline_html == f"<del>{first.previous_text}</del><ins>{first.text}</ins>"
    assert (over.summary.renumbered, over.summary.added, over.summary.removed) == (0, 1, 1)
    assert over.summary.modified == count + 1


async def test_the_api_stops_pairing_by_similarity_at_its_cap_where_the_feed_does_not(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    """Fifty articles that moved and changed are paired by similarity (2,500 pairs); with
    fifty-one (2,601 pairs) the diff skips that pass and shows them removed and added,
    while the pipeline, whose cap is 100,000 pairs, published them as renumbered."""

    def article(n: int, *, moved: bool) -> tuple[str, None, str]:
        words = " ".join(f"woord{n}x{k}" for k in range(10))
        return (str(100 + n if moved else n), None, f"{words} gewijzigd" if moved else words)

    for native_id, count in (("FIFTY", 50), ("FIFTY1", 51)):
        before = [article(n, moved=False) for n in range(1, count + 1)]
        after = [article(n, moved=True) for n in range(1, count + 1)]
        await seed.toy({"native_id": native_id, "version": f"{native_id}@1", "articles": before})
        await seed.toy(
            {
                "native_id": native_id,
                "version": f"{native_id}@2",
                "valid_from": "2026-07-01",
                "articles": after,
            }
        )
    for native_id, count, renumbered in (("FIFTY1", 51, 0), ("FIFTY", 50, 50)):
        work_id = await seed.work_id(native_id)
        body = client.get(
            f"/v1/works/{work_id}/diff",
            params={"from": "2026-03-01", "to": "2026-08-01"},
            headers=headers,
        ).json()
        summary = body["summary"]
        assert summary["renumbered"] == renumbered, native_id
        assert summary["added"] == summary["removed"] == count - renumbered
        assert body["redline"] == "fine"  # well under the token budget: the cap did it
        feed = client.get(
            "/v1/changes", params={"work": work_id, "limit": 1000}, headers=headers
        ).json()
        kinds = [event["kind"] for event in feed["data"]]
        assert kinds.count("renumbered") == count, native_id


# --- a large law: bounded, and off the event loop ------------------------------------ #

BW1 = Path(__file__).resolve().parents[3] / "src/lawc/collectors/nl_bwb/fixtures/bw1.expected.json"
LAW_ARTICLES = 2_000
ARTICLE_WORDS = 150
LONG_WORDS = 3_000  # every 500th article, as long as a long annex
CHANGED_EVERY = 50  # these articles also change their text when they move
DIFF_SECONDS = 5.0  # generous: 0.7 s on a laptop, against 8 s before the diff was bounded
LOOP_STALL_SECONDS = 0.25  # the event loop may go this long without running a timer


def _recodified_law() -> tuple[list[tuple[str, None, str]], list[tuple[str, None, str]]]:
    """A law of real Dutch legal words (BW Book 1), then the same law recodified: a new
    article 1 moves every article up by one, and every 50th also changes its text."""
    expected = json.loads(BW1.read_text(encoding="utf-8"))
    words = " ".join(provision["text"] for provision in expected["provisions"]).split()
    span = len(words) - LONG_WORDS

    def text(k: int, size: int) -> str:
        start = (k * 151) % span
        return " ".join(words[start : start + size])

    before = [
        (str(k), None, text(k, LONG_WORDS if k % 500 == 0 else ARTICLE_WORDS))
        for k in range(1, LAW_ARTICLES + 1)
    ]
    assert len({body for _, _, body in before}) == len(before)  # every move is unambiguous
    after = [("1", None, "Dit artikel is nieuw.")]
    for number, _, body in before:
        k = int(number)
        if k % CHANGED_EVERY == 0:
            body = body.replace(" ", " niet ", 1) + " Deze bepaling is gewijzigd."
        after.append((str(k + 1), None, body))
    return before, after


async def test_a_large_recodified_law_diffs_in_bounded_time_off_the_event_loop(
    make_app: Callable[..., FastAPI],
    headers: dict[str, str],
    seed: "Seeder",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Thousands of provisions, some 3,000 words long, every one renumbered: the diff
    answers within DIFF_SECONDS, and while it is computed the event loop keeps running
    (a 10 ms timer is never late by LOOP_STALL_SECONDS), because the CPU work runs in a
    worker thread. The app runs on this test's own event loop, so the timer shares it.

    Time in which Python collects garbage does not count: it stops every thread, and in a
    process that has run a thousand tests a full collection takes 0.3 s on CI (#148)."""
    from lawc.api.routes import works

    before, after = _recodified_law()
    await seed.toy({"native_id": "BIG", "version": "BIG@1", "articles": before})
    await seed.toy(
        {"native_id": "BIG", "version": "BIG@2", "valid_from": "2026-07-01", "articles": after}
    )
    work_id = await seed.work_id("BIG")

    threads: list[int] = []
    real_diff = works.diff_changes

    def recording_diff(
        old: Sequence[ProvisionText], new: Sequence[ProvisionText]
    ) -> "works.DiffResult":
        threads.append(threading.get_ident())
        return real_diff(old, new)

    monkeypatch.setattr(works, "diff_changes", recording_diff)

    done = asyncio.Event()
    ticks: list[tuple[float, float]] = []
    collections: list[tuple[float, float]] = []
    collecting_since = 0.0

    def on_collection(phase: str, info: dict[str, int]) -> None:
        nonlocal collecting_since
        if phase == "start":
            collecting_since = time.perf_counter()
        else:
            collections.append((collecting_since, time.perf_counter()))

    async def timer() -> None:
        while not done.is_set():
            started = time.perf_counter()
            await asyncio.sleep(0.01)
            ticks.append((started, time.perf_counter()))

    def stall(started: float, ended: float) -> float:
        """Worked out afterwards: the timer can wake before a collection is written down."""
        collecting = sum(max(0.0, min(ended, e) - max(started, s)) for s, e in collections)
        return ended - started - 0.01 - collecting

    async def diff(http: httpx2.AsyncClient) -> tuple[httpx2.Response, float]:
        try:
            started = time.perf_counter()
            response = await http.get(
                f"/v1/works/{work_id}/diff",
                params={"from": "2026-03-01", "to": "2026-08-01"},
                headers=headers,
                timeout=120,
            )
            return response, time.perf_counter() - started
        finally:
            done.set()

    transport = httpx2.ASGITransport(app=make_app())
    async with httpx2.AsyncClient(transport=transport, base_url="http://api.test") as http:
        gc.callbacks.append(on_collection)
        try:
            (response, seconds), _ = await asyncio.gather(diff(http), timer())
        finally:
            gc.callbacks.remove(on_collection)

    assert response.status_code == 200, response.text[:500]
    assert seconds < DIFF_SECONDS, seconds
    assert threads and threading.get_ident() not in threads
    longest = max(stall(*tick) for tick in ticks)
    assert longest < LOOP_STALL_SECONDS, (longest, seconds)
    body = response.json()
    changed = LAW_ARTICLES // CHANGED_EVERY
    assert body["summary"] == {
        "added": 1 + changed,
        "removed": changed,
        "modified": 0,
        "renumbered": LAW_ARTICLES - changed,
        "unchanged": 0,
    }
    # Every article moved, so the provisions that differ are the whole law: coarse.
    assert body["redline"] == "coarse"
    assert {change["redline"] for change in body["changes"]} == {"coarse"}

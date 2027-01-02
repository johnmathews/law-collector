"""What the API says of a text that shows a change in place (W87)."""

from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient

from lawc.api.routes.search import BREAK, marked_headline
from lawc.marked_text import MARKED_CHANGES

if TYPE_CHECKING:
    from tests.api.routes.conftest import Seeder

ARTICLE = ("[-1-]{+2+}", "Vogels", "Richtlijn [-79-]{+2009+} & <meer>")


Article = tuple[str, str, str]


async def _publish(seed: "Seeder", *, marked: bool, article: Article = ARTICLE) -> int:
    harness = seed.harness("toy_source")
    raw, document = harness.document("ACT", version="ACT@1", articles=[article])
    if marked:
        metadata = {**document.expression.metadata, MARKED_CHANGES: True}
        document = document.model_copy(
            update={"expression": document.expression.model_copy(update={"metadata": metadata})}
        )
    outcome = await harness.publish_items((raw, document))
    assert outcome.published, outcome.reason
    return await seed.work_id("ACT")


async def test_a_marked_version_says_so_and_gives_its_text_in_colours(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    work = await _publish(seed, marked=True)
    whole: dict[str, Any] = client.get(f"/v1/works/{work}", headers=headers).json()
    [article] = whole["provisions"]
    assert whole["version"]["marked_changes"] is True
    assert article["text"] == ARTICLE[2]
    assert article["redline_html"] == (
        "<del>1</del><ins>2</ins> Vogels\nRichtlijn <del>79</del><ins>2009</ins> &amp; &lt;meer&gt;"
    )
    one = client.get(f"/v1/works/{work}/provisions/{article['path']}", headers=headers).json()
    assert one["version"]["marked_changes"] is True
    assert one["provision"] == article


async def test_the_same_characters_mean_nothing_in_another_version(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    work = await _publish(seed, marked=False)
    whole: dict[str, Any] = client.get(f"/v1/works/{work}", headers=headers).json()
    assert whole["version"]["marked_changes"] is False
    assert whole["provisions"][0]["redline_html"] is None
    assert whole["provisions"][0]["text"] == ARTICLE[2]


def _found(client: TestClient, headers: dict[str, str], q: str) -> list[dict[str, Any]]:
    answer = client.get("/v1/search", params={"q": q}, headers=headers)
    assert answer.status_code == 200, answer.text
    hits: list[dict[str, Any]] = answer.json()["data"]
    return hits


BIRDS = ("2", "{+Over vogels+}", "De Richtlijn [-79/409-]{+2009/147+} vogels geldt <b>hier</b>.")


@pytest.mark.parametrize(
    ("q", "found"),
    [
        ("2009/147", True),
        ("79/409", True),
        ('"richtlijn 2009/147 vogels geldt"', True),  # a phrase over the signs, as it will read
        ('"richtlijn 79/409 vogels geldt"', True),  # and as it read
        ('"79/409 2009/147"', False),  # nobody reads both in a row
        ("richtlijn -409", True),
        ("richtlijn -79/409", False),  # the old words are words of this text
        ("vogels", True),
        ("vissen", False),
    ],
)
async def test_a_marked_text_is_found_by_its_old_and_its_new_words(
    client: TestClient, headers: dict[str, str], seed: "Seeder", q: str, found: bool
) -> None:
    await _publish(seed, marked=True, article=BIRDS)
    assert bool(_found(client, headers, q)) is found


async def test_the_snippet_of_a_marked_text_keeps_its_signs(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    await _publish(seed, marked=True, article=BIRDS)
    [hit] = _found(client, headers, "2009/147")
    assert hit["snippet"] == BIRDS[2]
    assert hit["snippet_html"] == (
        "De Richtlijn [-79/409-]{+<mark>2009/147</mark>+} vogels geldt &lt;b&gt;hier&lt;/b&gt;."
    )
    assert hit["version"]["marked_changes"] is True


@pytest.mark.parametrize(("signs", "other"), [(("[-", "-]"), "{+"), (("{+", "+}"), "[-")])
async def test_a_snippet_from_the_middle_of_removed_words_says_that_they_are(
    client: TestClient, headers: dict[str, str], seed: "Seeder", signs: tuple[str, str], other: str
) -> None:
    """Without its signs, a piece of a long removed section would read as text that stays."""
    words = "woord " * 300
    body = f"Begin {signs[0]}{words}zeldzaam {words}einde{signs[1]} slot"
    await _publish(seed, marked=True, article=("1", "Kop", body))
    [hit] = _found(client, headers, "zeldzaam")
    assert hit["snippet"].startswith(f"{signs[0]}zeldzaam woord")
    assert hit["snippet"].endswith(f"woord{signs[1]}")
    assert other not in hit["snippet"]


def test_a_headline_that_cannot_be_placed_becomes_the_start_of_the_text() -> None:
    source = f"[-{BREAK}oud {'woord ' * 60}"
    assert marked_headline(source, "iets anders").startswith("[-oud woord")
    assert marked_headline(source, "iets anders").endswith("woord-]")

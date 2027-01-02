"""What the API says of a text that shows a change in place (W87)."""

from typing import TYPE_CHECKING, Any

from fastapi.testclient import TestClient

from lawc.marked_text import MARKED_CHANGES

if TYPE_CHECKING:
    from tests.api.routes.conftest import Seeder

ARTICLE = ("[-1-]{+2+}", "Vogels", "Richtlijn [-79-]{+2009+} & <meer>")


async def _publish(seed: "Seeder", *, marked: bool) -> int:
    harness = seed.harness("toy_source")
    raw, document = harness.document("ACT", version="ACT@1", articles=[ARTICLE])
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

"""What the API says of an article that a later act deleted (W86): the act, since when if that
is known, and a feed without corrections."""

from collections.abc import Awaitable, Callable
from datetime import date
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.collectors.base import DELETED_KEY
from lawc.db.models import Source
from lawc.db.models.missing import MissingReason, MissingVersion

if TYPE_CHECKING:
    from tests.api.routes.conftest import Seeder

ACT, OTHER = "32025D1096", "32020D0001"
OIL = ("1", None, "Oil may be sold.")
GAS = ("5", None, "Gas may be sold.")
GONE = ("5", None, "Deleted by Decision (EU) 2025/1096")

type Publish = Callable[..., Awaitable[None]]


@pytest.fixture
def publish(seed: "Seeder") -> Publish:
    """`publish(1, OIL, GAS)`: a version of the law that starts on 1 January 2021 and so on.
    `deleted` is what its reader says is gone; None is a reader that does not look."""

    async def one(
        version: int, *articles: Any, deleted: dict[str, str] | None = None, **fields: Any
    ) -> None:
        harness = seed.harness("toy_source")
        raw, document = harness.document(
            "WET",
            version=f"WET@{version}",
            valid_from=f"202{version}-01-01",
            articles=articles,
            **fields,
        )
        if deleted is not None:
            metadata = {**document.expression.metadata, DELETED_KEY: deleted}
            document = document.model_copy(
                update={"expression": document.expression.model_copy(update={"metadata": metadata})}
            )
        outcome = await harness.publish_items((raw, document))
        assert outcome.published, outcome.reason

    return one


@pytest.fixture
def last(client: TestClient, headers: dict[str, str]) -> Callable[[], dict[str, Any]]:
    """The newest event of the feed."""

    def read() -> dict[str, Any]:
        event: dict[str, Any] = client.get("/v1/changes", headers=headers).json()["data"][-1]
        return event

    return read


def _gone(event: dict[str, Any]) -> tuple[str | None, str | None]:
    provision = event["provision"]
    return provision["deleted_by"], provision["deleted_since"]


async def test_the_text_names_the_act_as_data(
    client: TestClient, headers: dict[str, str], seed: "Seeder", publish: Publish
) -> None:
    await publish(1, OIL, GONE, ("6", None, "Deleted"), deleted={"art5": ACT, "art6": ""})
    work = await seed.work_id("WET")

    whole = client.get(f"/v1/works/{work}", headers=headers).json()

    assert [(p["path"], p["text"], p["deleted_by"]) for p in whole["provisions"]] == [
        ("art1", "Oil may be sold.", None),
        ("art5", "Deleted by Decision (EU) 2025/1096", ACT),
        ("art6", "Deleted", None),
    ]


async def test_a_deletion_is_dated_by_the_version_that_brings_it(
    publish: Publish, last: Callable[[], dict[str, Any]]
) -> None:
    await publish(1, OIL, GAS, deleted={})
    await publish(2, OIL, GONE, deleted={"art5": ACT})

    event = last()

    assert (event["kind"], event["correction"]) == ("modified", False)
    assert _gone(event) == (ACT, "2022-01-01")


async def test_a_change_of_another_article_says_nothing_of_a_deletion(
    publish: Publish, last: Callable[[], dict[str, Any]]
) -> None:
    await publish(1, OIL, GONE, deleted={"art5": ACT})
    await publish(2, ("1", None, "Oil may be bought."), GONE, deleted={"art5": ACT})

    assert _gone(last()) == (None, None)


async def test_a_corrected_version_is_dated_by_the_first_with_the_deletion(
    seed: "Seeder", publish: Publish, last: Callable[[], dict[str, Any]]
) -> None:
    later = seed.harness("toy_source").later
    await publish(1, OIL, GAS, deleted={})
    await publish(2, OIL, GONE, deleted={"art5": ACT})
    await publish(3, OIL, GAS)
    await publish(3, OIL, GONE, deleted={"art5": ACT}, retrieved_at=later)

    event = last()

    assert event["correction"] is True
    assert _gone(event) == (ACT, "2022-01-01")


@pytest.mark.parametrize(
    "before",
    [None, {"art5": OTHER}],
    ids=["an older reader read the one before", "another act had deleted it"],
)
async def test_the_one_before(
    publish: Publish, last: Callable[[], dict[str, Any]], before: dict[str, str] | None
) -> None:
    await publish(1, OIL, GAS, deleted=before)
    await publish(2, OIL, GONE, deleted={"art5": ACT})

    assert _gone(last()) == (ACT, None if before is None else "2022-01-01")


async def test_without_a_version_before_it_no_date_is_known(
    seed: "Seeder", publish: Publish, last: Callable[[], dict[str, Any]]
) -> None:
    await publish(1, OIL, GAS)
    later = seed.harness("toy_source").later
    await publish(1, OIL, GONE, deleted={"art5": ACT}, retrieved_at=later)

    assert _gone(last()) == (ACT, None)


@pytest.mark.parametrize(
    ("missing", "language", "since"),
    [
        ("2021-06-01", "nl", None),
        ("2021-06-01", "en", "2022-01-01"),
        ("2020-06-01", "nl", "2022-01-01"),
        ("2022-06-01", "nl", "2022-01-01"),
    ],
    ids=["between", "between, in another language", "before", "after"],
)
async def test_a_version_that_we_know_we_miss(
    publish: Publish,
    last: Callable[[], dict[str, Any]],
    sessions: async_sessionmaker[AsyncSession],
    missing: str,
    language: str,
    since: str | None,
) -> None:
    await publish(1, OIL, GAS, deleted={})
    await publish(2, OIL, GONE, deleted={"art5": ACT})
    async with sessions.begin() as session:
        source = await session.scalar(select(Source.id).where(Source.key == "toy_source"))
        assert source is not None
        session.add(
            MissingVersion(
                source_id=source,
                native_id="WET@x",
                work_native_id="WET",
                language=language,
                valid_from=date.fromisoformat(missing),
                reason=MissingReason.NOT_READABLE,
            )
        )

    assert _gone(last()) == (ACT, since)


async def test_a_withdrawn_version_between(
    client: TestClient, headers: dict[str, str], seed: "Seeder", publish: Publish
) -> None:
    """Nobody can say any more whether the text had the deletion then."""
    await publish(1, OIL, GAS, deleted={})
    await publish(2, OIL, GONE, deleted={"art5": ACT})
    await publish(3, OIL, ("5", None, "Gas is back."), deleted={})
    await publish(4, OIL, GONE, deleted={"art5": ACT})

    def dates() -> list[str | None]:
        feed = client.get("/v1/changes", headers=headers).json()["data"]
        provisions = [event["provision"] for event in feed if event["provision"]]
        return [found["deleted_since"] for found in provisions if found["deleted_by"]]

    assert dates() == ["2022-01-01", "2024-01-01"]
    harness = seed.harness("toy_source")
    withdrawal = harness.withdrawal("WET", expression_native_id="WET@3", language="nl")
    outcome = await harness.publish_items(withdrawal, staged_at=harness.later)
    assert outcome.published, outcome.reason

    assert dates() == ["2022-01-01", None]


async def test_a_feed_without_corrections(
    client: TestClient, headers: dict[str, str], seed: "Seeder", publish: Publish
) -> None:
    later = seed.harness("toy_source").later
    await publish(1, OIL, GAS)
    await publish(1, OIL, GONE, deleted={"art5": ACT}, retrieved_at=later)
    await publish(2, ("1", None, "Oil may be bought."), GONE, deleted={"art5": ACT})

    def read(**query: Any) -> list[tuple[str, bool]]:
        page = client.get("/v1/changes", params=query, headers=headers).json()
        return [(event["kind"], event["correction"]) for event in page["data"]]

    assert read() == [("added", False), ("modified", True), ("modified", False)]
    assert read(corrections="true") == read()
    assert read(corrections="false") == [("added", False), ("modified", False)]

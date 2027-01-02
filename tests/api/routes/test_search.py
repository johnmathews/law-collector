"""Full-text search over the provisions valid on a date, each row in its own language (W14)."""

from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING, Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Select, create_engine, exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from lawc.api.routes import search, works
from lawc.api.routes.search import SearchRequest, hits_statement, matches, search_configs
from lawc.api.routes.works import holds_on, today_by_jurisdiction
from lawc.api.schemas.common import SEARCH_CURSOR, encode_cursor
from lawc.db.models import Expression, ProvisionVersion, Work

if TYPE_CHECKING:
    from tests.api.conftest import FrozenClock
    from tests.api.routes.conftest import ExpectProblem, Seeder

GIN_INDEX = "ix_provision_version_text_search"
MARKED_INDEX = "ix_provision_version_marked_search"
# The Postgres dialect, to compile statements; this engine never connects.
DIALECT = create_engine("postgresql+psycopg://").dialect
NOW = datetime(2026, 12, 14, 17, 0, tzinfo=UTC)
RENTAL = (
    ("1", "Vorm", "De huurovereenkomst wordt schriftelijk aangegaan."),
    ("2", None, "Deze bepaling gaat over iets anders."),
)


def _hits(client: TestClient, headers: dict[str, str], **params: Any) -> list[dict[str, Any]]:
    response = client.get("/v1/search", params=params, headers=headers)
    assert response.status_code == 200, response.text
    hits: list[dict[str, Any]] = response.json()["data"]
    return hits


def _where(hits: list[dict[str, Any]]) -> list[tuple[str, str]]:
    return [(hit["work"]["native_id"], hit["provision"]["path"]) for hit in hits]


# --- acceptance: Dutch stemming ------------------------------------------------------- #


async def test_a_dutch_search_for_the_plural_matches_the_singular_through_stemming(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    """W14 criterion 5. Synthetic Dutch text (no golden fixture says "huurovereenkomst").
    The same words in a row whose language has no stemmer (Polish: `simple`) are not
    found by the plural, so the match comes from the Dutch row's own configuration."""
    await seed.toy(
        {"native_id": "HUUR", "title": "Huurwet", "articles": RENTAL},
        {"native_id": "PL", "language": "pl", "articles": RENTAL[:1]},
    )
    for params in ({"q": "huurovereenkomsten", "lang": "nl"}, {"q": "huurovereenkomsten"}):
        hits = _hits(client, headers, **params)
        assert _where(hits) == [("HUUR", "art1")], params
    [hit] = _hits(client, headers, q="huurovereenkomsten")
    work_id = await seed.work_id("HUUR")
    assert hit["as_of"] == "2026-12-14"
    assert hit["provision"] == {"path": "art1", "number": "1", "heading": "Vorm"}
    assert hit["version"]["language"] == "nl"
    assert hit["version"]["provenance"]["source"] == "toy_source"
    assert hit["url"] == f"/v1/works/{work_id}/provisions/art1?as_of=2026-12-14&lang=nl"
    assert hit["snippet"] == "De huurovereenkomst wordt schriftelijk aangegaan."
    assert hit["snippet_html"] == "De <mark>huurovereenkomst</mark> wordt schriftelijk aangegaan."
    assert hit["rank"] > 0
    assert hit["unapplied_effects"] == []
    # The singular is an exact word in both rows, so both match it.
    assert sorted(_where(_hits(client, headers, q="huurovereenkomst"))) == [
        ("HUUR", "art1"),
        ("PL", "art1"),
    ]
    assert _where(_hits(client, headers, q="huurovereenkomst", lang="pl")) == [("PL", "art1")]


async def test_real_gazette_text_is_found_by_another_form_of_the_word(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    """Real data: the parliamentary questions say "huurwoning"; Dutch stems "huurwoningen"
    to the same word."""
    await seed.golden("nl_op", "kv_tk_questions")
    hits = _hits(client, headers, q="huurwoningen", lang="nl")
    assert sorted(path for _, path in _where(hits)) == ["vraag-10", "vraag-3", "vraag-9"]
    assert all("<mark>huurwoning</mark>" in hit["snippet_html"] for hit in hits)


# --- the GIN index ---------------------------------------------------------------------- #


async def _plan(
    sessions: async_sessionmaker[AsyncSession], statement: Select[Any], *, seqscan: bool = True
) -> str:
    """Postgres's plan for `statement` (with sequential scans discouraged, unless `seqscan`)."""
    async with sessions() as session:
        connection = await session.connection()
        if not seqscan:
            await connection.exec_driver_sql("SET LOCAL enable_seqscan = off")
        sql = statement.compile(dialect=DIALECT, compile_kwargs={"literal_binds": True})
        result = await connection.exec_driver_sql(f"EXPLAIN {sql}")
        return "\n".join(str(row[0]) for row in result)


async def _seed_and_analyze(seed: "Seeder", sessions: async_sessionmaker[AsyncSession]) -> None:
    """About a thousand real provisions, and fresh statistics, so the planner chooses as it
    would in production rather than for an empty table."""
    await seed.golden("nl_bwb", "bw1", "grondwet", "treaty")
    async with sessions() as session:
        connection = await session.connection()
        await connection.exec_driver_sql("ANALYZE")
        await session.commit()


async def test_the_search_condition_can_use_the_gin_index(
    seed: "Seeder", sessions: async_sessionmaker[AsyncSession]
) -> None:
    """One test per text-search configuration, each with a constant query: Postgres
    scans the GIN index for each and ORs the bitmaps (`BitmapOr`); with `lang`, one scan. The
    index of the texts with signs is read beside it each time (`marked_search`).

    Sequential scans are discouraged because at a thousand rows reading them all is
    cheaper than sixteen index scans; with a production-sized table the planner picks
    the index on its own. The point here is that it can."""
    await _seed_and_analyze(seed, sessions)
    for request, tests in (
        (SearchRequest(q="huurovereenkomsten"), len(search_configs(None))),
        (SearchRequest(q="huur", lang="nl"), 1),
    ):
        plan = await _plan(
            sessions, select(ProvisionVersion.id).where(matches(request)), seqscan=False
        )
        assert f"Bitmap Index Scan on {GIN_INDEX}" in plan, plan
        assert "BitmapOr" in plan, plan
        assert plan.count(GIN_INDEX) == plan.count(MARKED_INDEX) == tests


async def test_pin_a_query_that_takes_its_configuration_from_the_row_cannot_use_the_index(
    seed: "Seeder", sessions: async_sessionmaker[AsyncSession]
) -> None:
    """Pin of Postgres behaviour, the reason for the test above: when the query depends on
    the row (`websearch_to_tsquery(search_config, ...)`), the index is unusable even with
    sequential scans discouraged: every row is read and filtered."""
    await _seed_and_analyze(seed, sessions)
    per_row = select(ProvisionVersion.id).where(
        ProvisionVersion.text_search.bool_op("@@")(
            func.websearch_to_tsquery(ProvisionVersion.search_config, "huurovereenkomsten")
        )
    )
    plan = await _plan(sessions, per_row, seqscan=False)
    assert GIN_INDEX not in plan, plan
    assert "Filter: (text_search @@ websearch_to_tsquery(search_config" in plan, plan


# --- what is searched ------------------------------------------------------------------ #


async def test_search_reads_the_text_valid_on_as_of(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    """Real data: "operaties" is only in the regulation's version that ended on
    2026-12-04, and the Grondwet does not use it."""
    await seed.golden("nl_bwb", "regulation_v0", "regulation_v1", "regulation_latest")
    await seed.golden("nl_bwb", "grondwet")
    assert _hits(client, headers, q="operaties") == []
    [hit] = _hits(client, headers, q="operaties", as_of="2026-12-04")
    assert hit["provision"]["path"] == "/Artikel1"
    assert hit["version"]["native_id"] == "BWBR0039792_2026-08-11_1"
    assert hit["as_of"] == "2026-12-04"
    assert "<mark>operaties</mark>" in hit["snippet_html"]
    assert hit["url"].endswith("/provisions/Artikel1?as_of=2026-12-04&lang=nl")
    phrase = _hits(client, headers, q='"gelijke gevallen"', source="nl_bwb")
    assert _where(phrase) == [("BWBR0001840", "/Hoofdstuk1/Artikel1")]


async def test_search_filters_and_leaves_out_withdrawn_works(
    client: TestClient, headers: dict[str, str], seed: "Seeder", expect_problem: "ExpectProblem"
) -> None:
    await seed.toy(
        {"native_id": "A", "type": "wet", "articles": RENTAL},
        {"native_id": "B", "type": "besluit", "articles": RENTAL},
        {"native_id": "C", "articles": RENTAL},
    )
    a = await seed.work_id("A")
    assert _where(_hits(client, headers, q="huurovereenkomst", work=a)) == [("A", "art1")]
    assert _where(_hits(client, headers, q="huurovereenkomst", type="besluit")) == [("B", "art1")]
    assert len(_hits(client, headers, q="huurovereenkomst", jurisdiction="XX")) == 3
    assert _hits(client, headers, q="huurovereenkomst", source="nl_bwb") == []
    await seed.toy(seed.withdrawal("C"))
    assert sorted(_where(_hits(client, headers, q="huurovereenkomst"))) == [
        ("A", "art1"),
        ("B", "art1"),
    ]
    invalid: list[dict[str, Any]] = [{}, {"q": ""}, {"q": "x" * 501}, {"q": "huur", "limit": 101}]
    for params in invalid:
        expect_problem(
            client.get("/v1/search", params=params, headers=headers), 422, "invalid-request"
        )
    body = expect_problem(
        client.get("/v1/search", params={"q": "huur", "source": "nope"}, headers=headers),
        422,
        "invalid-request",
    )
    assert "nl_bwb" in body["detail"]


async def test_search_pages_by_rank(
    client: TestClient, headers: dict[str, str], seed: "Seeder", expect_problem: "ExpectProblem"
) -> None:
    await seed.toy(*({"native_id": f"S{n}", "articles": RENTAL} for n in range(3)))
    every = _where(_hits(client, headers, q="huurovereenkomst"))
    assert len(every) == 3
    first = client.get(
        "/v1/search", params={"q": "huurovereenkomst", "limit": 2}, headers=headers
    ).json()
    assert first["has_more"] is True
    second = client.get(
        "/v1/search",
        params={"q": "huurovereenkomst", "limit": 2, "cursor": first["next_cursor"]},
        headers=headers,
    ).json()
    assert second["has_more"] is False and second["next_cursor"] is None
    assert _where(first["data"]) + _where(second["data"]) == every
    changes_cursor = client.get("/v1/changes", headers=headers).json()["next_cursor"]
    expect_problem(
        client.get("/v1/search", params={"q": "huur", "cursor": changes_cursor}, headers=headers),
        422,
        "invalid-request",
    )


async def test_snippets_escape_source_text_and_mark_only_the_matches(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    """`ts_headline` drops what its parser takes for tags but keeps other angle brackets,
    so the snippet is escaped; markers in the source text never become `<mark>`."""
    hostile = 'De huurovereenkomst: x < y & "z" <scr<script>ipt> \ue000eind\ue001.'
    await seed.toy({"native_id": "XSS", "articles": (("1", None, hostile),)})
    [hit] = _hits(client, headers, q="huurovereenkomst")
    html = hit["snippet_html"]
    stripped = html.replace("<mark>", "").replace("</mark>", "")
    assert "<" not in stripped and ">" not in stripped
    assert "<mark>huurovereenkomst</mark>" in html
    assert "x &lt; y &amp; &quot;z&quot;" in html and "&lt;scr" in html
    assert html.count("<mark>") == html.count("</mark>") == 1
    assert "x < y" in hit["snippet"]
    assert "<mark>" not in hit["snippet"]
    assert "\ue000" not in hit["snippet"] and "\ue001" not in html
    assert "  " not in hit["snippet"]


async def test_rank_puts_a_heading_match_first(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    await seed.toy(
        {"native_id": "BODY", "articles": (("1", None, "Iets over de huurprijs."),)},
        {"native_id": "HEAD", "articles": (("1", "Huurprijs", "Iets anders."),)},
    )
    assert [native for native, _ in _where(_hits(client, headers, q="huurprijs"))] == [
        "HEAD",
        "BODY",
    ]


def test_the_default_date_is_per_jurisdiction() -> None:
    """Without `as_of`, each row is compared with today in its own jurisdiction."""
    statement = hits_statement(
        SearchRequest(q="x"),
        now=datetime(2026, 12, 31, 23, 30, tzinfo=UTC),
        as_of=None,
        limit=1,
        offset=0,
    )
    sql = str(statement.compile(dialect=DIALECT, compile_kwargs={"literal_binds": True}))
    assert "'2027-01-01'" in sql and "'2026-12-31'" in sql
    fixed = hits_statement(SearchRequest(q="x"), now=NOW, as_of=date(2020, 1, 1), limit=1, offset=0)
    assert "'2020-01-01'" in str(
        fixed.compile(dialect=DIALECT, compile_kwargs={"literal_binds": True})
    )


async def _two_countries(seed: "Seeder", sessions: async_sessionmaker[AsyncSession]) -> None:
    """A Dutch law and one of a country on UTC, each with a new version from 5 December."""
    for name in ("UTC", "NL"):
        for version, start in (("1", "2026-01-01"), ("2", "2026-12-05")):
            native = {"native_id": name, "version": f"{name}@{version}", "valid_from": start}
            await seed.toy(native | {"articles": (("1", None, f"Huurprijs {version}."),)})
    async with sessions.begin() as session:
        await session.execute(update(Work).where(Work.native_id == "NL").values(jurisdiction="NL"))


async def test_around_midnight_each_law_is_read_on_its_own_countrys_day(
    client: TestClient,
    headers: dict[str, str],
    seed: "Seeder",
    sessions: async_sessionmaker[AsyncSession],
    clock: "FrozenClock",
) -> None:
    """At 23:30 UTC on 4 December it is already the 5th in Amsterdam."""
    await _two_countries(seed, sessions)
    clock.now = datetime(2026, 12, 4, 23, 30, tzinfo=UTC)
    hits = _hits(client, headers, q="huurprijs")
    assert {hit["work"]["native_id"]: hit["version"]["native_id"] for hit in hits} == {
        "NL": "NL@2",
        "UTC": "UTC@1",
    }


async def test_the_version_in_force_is_the_same_inside_another_query(
    seed: "Seeder", sessions: async_sessionmaker[AsyncSession]
) -> None:
    """Used in a subquery, the rule once looked at every work in the table for its date. Then a
    law on UTC had no version in force while a Dutch one was a day further."""
    await _two_countries(seed, sessions)
    day = today_by_jurisdiction(Work.jurisdiction, datetime(2026, 12, 4, 23, 30, tzinfo=UTC))
    served = select(Expression.native_id).join(Work).where(holds_on(Expression, day))
    nested = select(Work.native_id).where(
        exists().where(Expression.work_id == Work.id, holds_on(Expression, day))
    )
    async with sessions() as session:
        assert set(await session.scalars(served)) == {"NL@2", "UTC@1"}
        assert set(await session.scalars(nested)) == {"NL", "UTC"}


# --- bounded searches ------------------------------------------------------------------ #


async def test_a_query_with_no_word_to_find_is_refused_and_a_language_without_one_skipped(
    client: TestClient, headers: dict[str, str], seed: "Seeder", expect_problem: "ExpectProblem"
) -> None:
    """Only excluded words, only words too common to index, or no words: such a query
    matches nearly every row and cannot use the index. Refused when no language searched
    has a word to find; a language in which it has none is not searched."""
    await seed.toy(
        {"native_id": "HUUR", "title": "Huurwet", "articles": RENTAL},
        {"native_id": "PL", "language": "pl", "articles": RENTAL[:1]},
    )
    for params in (
        {"q": "-huurovereenkomst"},
        {"q": "huurovereenkomst or -pacht"},
        {"q": '"'},
        {"q": "de", "lang": "nl"},
    ):
        response = client.get("/v1/search", params=params, headers=headers)
        body = expect_problem(response, 422, "invalid-request")
        assert body["errors"] == [{"location": "query.q", "message": "no word to find"}], params
        assert "add a word to find" in body["detail"], params
    # Dutch drops "de", so `de -pacht` has no word to find in Dutch and no Dutch row
    # matches, though none says "pacht". Polish (`simple`) keeps every word.
    assert _where(_hits(client, headers, q="de -pacht")) == [("PL", "art1")]
    assert sorted(_where(_hits(client, headers, q="huurovereenkomst -pacht"))) == [
        ("HUUR", "art1"),
        ("PL", "art1"),
    ]


async def test_search_serves_the_first_hits_and_refuses_a_cursor_past_them(
    client: TestClient,
    headers: dict[str, str],
    seed: "Seeder",
    expect_problem: "ExpectProblem",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deep page costs the database every page before it, so search serves the first
    1,000 hits. The page that reaches the cap ends there and still says more follow; its
    cursor is refused with a 422 that says to narrow the query."""
    deep = encode_cursor(SEARCH_CURSOR, 1000)
    body = expect_problem(
        client.get("/v1/search", params={"q": "huur", "cursor": deep}, headers=headers),
        422,
        "invalid-request",
    )
    assert body["errors"][0]["location"] == "query.cursor"
    assert "first 1,000 hits" in body["detail"] and "narrow" in body["detail"].lower()

    monkeypatch.setattr(search, "SEARCH_MAX_HITS", 4)
    await seed.toy(*({"native_id": f"S{n}", "articles": RENTAL} for n in range(6)))
    params: dict[str, Any] = {"q": "huurovereenkomst", "limit": 3}
    first = client.get("/v1/search", params=params, headers=headers).json()
    assert len(first["data"]) == 3 and first["has_more"] is True
    second = client.get(
        "/v1/search", params={**params, "cursor": first["next_cursor"]}, headers=headers
    ).json()
    assert len(second["data"]) == 1  # the 4th hit, the last one served
    assert second["has_more"] is True  # two more match
    past = client.get(
        "/v1/search", params={**params, "cursor": second["next_cursor"]}, headers=headers
    )
    assert "narrow" in expect_problem(past, 422, "invalid-request")["detail"].lower()


async def test_a_search_past_the_time_limit_is_a_503_problem_not_a_500(
    make_app: Callable[..., FastAPI],
    headers: dict[str, str],
    expect_problem: "ExpectProblem",
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A query cancelled by the statement timeout (SQLSTATE 57014) answers
    `503 query-timeout` with Retry-After, and the search detail says how to narrow."""

    def slow_hits(*_: Any, **__: Any) -> Select[Any]:
        return select(func.pg_sleep(2))

    monkeypatch.setattr(works, "READ_STATEMENT_TIMEOUT_MS", 200, raising=False)
    monkeypatch.setattr(search, "hits_statement", slow_hits)
    client = TestClient(make_app(), raise_server_exceptions=False)
    response = client.get("/v1/search", params={"q": "huur"}, headers=headers)
    body = expect_problem(response, 503, "query-timeout")
    assert response.headers["retry-after"] == "30"
    assert "0.2 seconds" in body["detail"]
    assert "narrow" in body["detail"].lower()
    assert "pg_sleep" not in response.text  # no SQL in a problem body

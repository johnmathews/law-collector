"""A portal that never answers is given up (docs/fetch-layer.md §3.5), issue #167.

No test waits: the portals move the test's clock by the time that their silence takes."""

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import httpx2
import pytest
from pydantic import SecretStr

from lawc.blobstore import sha256_hex
from lawc.config import Settings
from lawc.fetch import Fetcher, FetchOutcome, HostPolicy, PriorSnapshot
from lawc.fetch.errors import FetchStoppedError, HostClosedError, NoAnswerError
from lawc.fetch.pace import RUN_PATIENCE, MemoryPace
from lawc.fetch.silence import RUN_SILENCE, SilenceLimit, Silences

if TYPE_CHECKING:
    from tests.fetch.conftest import Portals

HOST, OTHER = "portal.example", "files.example"
URL, ELSEWHERE = f"https://{HOST}/docs", f"https://{OTHER}/docs"
HALF_AN_HOUR, FORTY_MINUTES, TWO_HOURS = 1800, 2400, 7200
Policy = Callable[..., HostPolicy]
Say = Callable[[httpx2.Request], httpx2.Response]


@pytest.fixture
def silent(portals: "Portals") -> Callable[..., Say]:
    """A portal that says nothing until the timeout of `seconds` has passed."""

    def make(seconds: float, error: type[httpx2.RequestError] = httpx2.ReadTimeout) -> Say:
        def say(request: httpx2.Request) -> httpx2.Response:
            portals.clock.now += seconds
            msg = "no answer"
            raise error(msg)

        return say

    return make


@pytest.fixture
def fetcher(portals: "Portals", policy: Policy) -> Callable[..., Fetcher]:
    def make(limit: SilenceLimit | None = RUN_SILENCE, **fields: Any) -> Fetcher:
        return Fetcher(
            {HOST: policy(**fields), OTHER: policy(**fields)},
            portals.store,
            transport=httpx2.MockTransport(portals.handle),
            clock=portals.clock,
            rng=lambda: 1.0,
            metrics=portals.metrics,
            pace=MemoryPace(portals.clock, RUN_PATIENCE),
            silence=limit,
        )

    return make


async def ask(fetcher: Fetcher, times: int, url: str = URL) -> int:
    """Ask so many documents; how many were asked before the host was given up."""
    for number in range(times):
        try:
            await fetcher.fetch(f"{url}/{number}")
        except NoAnswerError:
            return number
    return times


@pytest.mark.parametrize(
    ("seconds", "error"),
    [
        (120.0, httpx2.ReadTimeout),
        (60.0, httpx2.ReadTimeout),
        (10.0, httpx2.ConnectTimeout),
        (0.0, httpx2.ConnectError),
    ],
)
async def test_a_dead_portal_is_given_up_within_40_minutes(
    portals: "Portals",
    fetcher: Callable[..., Fetcher],
    silent: Callable[..., Say],
    seconds: float,
    error: type[httpx2.RequestError],
) -> None:
    portals.answers = [silent(seconds, error)]
    async with fetcher() as asking:
        asked = await ask(asking, 2000)
        sent = len(portals.calls)
        with pytest.raises(NoAnswerError) as caught:
            await asking.fetch(URL)
    assert 5 <= asked < 2000
    assert HALF_AN_HOUR <= portals.clock.now <= FORTY_MINUTES
    assert len(portals.calls) == sent, "a host that is given up gets no request"
    given_up = caught.value
    assert isinstance(given_up, FetchStoppedError)
    assert (given_up.host, given_up.requests) == (HOST, asked)
    minutes = int(portals.clock.now // 60)
    assert str(given_up) == (
        f"{HOST} gave an error or no answer to {asked} requests in a row, which took {minutes} "
        f"minutes, so it is given up for now. The last one: {error.__name__}: no answer"
    )


async def test_a_portal_with_only_server_errors_is_given_up_too(
    portals: "Portals", fetcher: Callable[..., Fetcher]
) -> None:
    portals.answers = [httpx2.Response(502, headers={"Retry-After": "60"})]
    async with fetcher() as asking:
        assert await ask(asking, 100) < 100
        with pytest.raises(NoAnswerError, match="The last one: HTTP 502"):
            await asking.fetch(URL)
    assert HALF_AN_HOUR <= portals.clock.now <= FORTY_MINUTES


async def test_a_row_of_broken_documents_is_no_dead_portal(
    portals: "Portals", fetcher: Callable[..., Fetcher]
) -> None:
    """The EU's portal always answers some documents with a 500, and at once."""
    portals.answers = [httpx2.Response(500)]
    async with fetcher(retry={"base_delay_seconds": 5.0}) as asking:
        assert await ask(asking, 60) == 60
    assert 5 * 60 < portals.clock.now < HALF_AN_HOUR


async def test_a_few_documents_that_time_out_are_no_dead_portal(
    portals: "Portals", fetcher: Callable[..., Fetcher], silent: Callable[..., Say]
) -> None:
    portals.answers = [silent(300)]
    async with fetcher() as asking:
        assert await ask(asking, 4) == 4
    assert portals.clock.now > HALF_AN_HOUR


@pytest.mark.parametrize("status", [200, 304, 404, 410, 400, 406, 429])
async def test_any_answer_sets_the_count_back(
    portals: "Portals", fetcher: Callable[..., Fetcher], silent: Callable[..., Say], status: int
) -> None:
    await portals.store.put(b"x")
    prior = PriorSnapshot(sha256_hex(b"x"), etag='"1"')
    dead = silent(120)
    async with fetcher() as asking:
        for _ in range(3):
            portals.answers = [dead]
            assert await ask(asking, 4) == 4
            portals.answers = [httpx2.Response(status)]
            assert (await asking.fetch(URL, prior=prior)).status == status
    assert portals.clock.now > 2 * HALF_AN_HOUR


async def test_a_try_that_an_answer_follows_does_not_count(
    portals: "Portals", fetcher: Callable[..., Fetcher], silent: Callable[..., Say]
) -> None:
    """Only the end of a request counts, after its retries."""
    dead = silent(120)
    for _ in range(10):
        portals.answers += [dead, dead, httpx2.Response(200, content=b"{}")]
    del portals.answers[0]  # the fixture's own
    async with fetcher() as asking:
        assert await ask(asking, 10) == 10
    assert portals.clock.now > HALF_AN_HOUR


async def test_two_hosts_count_apart(
    portals: "Portals", fetcher: Callable[..., Fetcher], silent: Callable[..., Say]
) -> None:
    dead = silent(60)

    def say(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(200, content=b"{}") if request.url.host == OTHER else dead(request)

    portals.answers = [say]
    async with fetcher() as asking:
        asked = 0
        while asked < 50 and await ask(asking, 1):
            await asking.fetch(ELSEWHERE)
            asked += 1
        assert 5 <= asked < 50
        assert (await asking.fetch(ELSEWHERE)).ok


async def test_a_redirect_counts_for_the_host_it_leads_to(
    portals: "Portals", fetcher: Callable[..., Fetcher], silent: Callable[..., Say]
) -> None:
    dead = silent(120)

    def say(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == HOST:
            return httpx2.Response(302, headers={"Location": ELSEWHERE})
        return dead(request)

    portals.answers = [say]
    async with fetcher() as asking:
        assert await ask(asking, 50) < 50
        with pytest.raises(NoAnswerError) as caught:
            await asking.fetch(URL)
    assert caught.value.host == OTHER


async def test_requests_side_by_side_count_together(
    portals: "Portals", fetcher: Callable[..., Fetcher], silent: Callable[..., Say]
) -> None:
    """Also those that wait for their turn when the limit is reached: they are not sent."""
    portals.answers = [silent(60)]
    numbers = iter(range(500))

    async def one_after_the_other(asking: Fetcher) -> None:
        for number in numbers:
            await asking.fetch(f"{URL}/{number}")

    async with fetcher(max_concurrency=2) as asking:
        ended = await asyncio.gather(
            *(one_after_the_other(asking) for _ in range(4)), return_exceptions=True
        )
        assert [type(one) for one in ended] == [NoAnswerError] * 4
        assert await ask(asking, 1) == 0
    assert HALF_AN_HOUR <= portals.clock.now <= FORTY_MINUTES


async def test_what_waited_for_its_turn_is_not_sent_any_more(
    portals: "Portals",
    fetcher: Callable[..., Fetcher],
    silent: Callable[..., Say],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    portals.answers, answer = [silent(60)], portals.handle

    async def while_others_queue(request: httpx2.Request) -> httpx2.Response:
        for _ in range(5):
            await asyncio.sleep(0)
        return await answer(request)

    monkeypatch.setattr(portals, "handle", while_others_queue)
    limit = SilenceLimit(requests=1, seconds=0)
    async with fetcher(limit, max_concurrency=1, retry={"max_attempts": 1}) as asking:
        found = await asyncio.gather(*(asking.fetch(URL) for _ in range(3)), return_exceptions=True)
    assert [isinstance(one, NoAnswerError) for one in found] == [False, True, True]
    assert len(portals.calls) == 1


async def test_who_sets_no_limit_goes_on(
    portals: "Portals", fetcher: Callable[..., Fetcher], silent: Callable[..., Say]
) -> None:
    portals.answers = [silent(120)]
    async with fetcher(None) as asking:
        assert await ask(asking, 30) == 30
        portals.answers = [httpx2.Response(200, content=b"{}")]
        assert (await asking.fetch(URL)).outcome is FetchOutcome.OK


# --- an address that answered before is asked once more ----------------------------------- #


@pytest.fixture
def broken(portals: "Portals", silent: Callable[..., Say]) -> list[str]:
    """A portal that answers all but its `/docs`, and the other paths that it was asked."""
    asked: list[str] = []
    dead = silent(60)

    def say(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.startswith("/docs"):
            return dead(request)
        asked.append(request.url.path)
        return httpx2.Response(200, content=b"x" * int(request.url.params.get("size", 9)))

    portals.answers = [say]
    return asked


async def test_an_address_that_answered_saves_the_host_twice(
    portals: "Portals", fetcher: Callable[..., Fetcher], broken: list[str]
) -> None:
    """Each time the whole limit counts again, here 10 documents. The third one ends it."""
    async with fetcher() as asking:
        await asking.fetch(f"https://{HOST}/list")
        kept = len(portals.store)
        assert await ask(asking, 200) == 30
        sent = len(portals.calls)
        with pytest.raises(NoAnswerError) as caught:
            await asking.fetch(URL)
    assert len(portals.calls) == sent == 1 + 30 * 3 + 2
    assert broken == ["/list"] * 3
    assert 3 * HALF_AN_HOUR <= portals.clock.now <= TWO_HOURS
    # What it says is about all of them, and does not call a portal dead that answered.
    assert caught.value.requests == 30
    minutes = f"{portals.clock.now / 60:.0f}"
    assert str(caught.value) == (
        f"{HOST} gave an error or no answer to 30 requests in a row, which took {minutes} minutes, "
        "so it is given up for now. In between, it still answered another address 2 times. The "
        "last one: ReadTimeout: no answer"
    )
    assert len(portals.store) == kept == 1
    results = {"host": HOST, "outcome": "ok"}
    assert portals.registry.get_sample_value("lawc_fetch_results_total", results) == 1


async def test_an_ordinary_answer_starts_both_counts_again(
    fetcher: Callable[..., Fetcher], broken: list[str]
) -> None:
    async with fetcher() as asking:
        for path in ("list", "other", "third"):
            await asking.fetch(f"https://{HOST}/{path}")
            assert await ask(asking, 25) == 25
        assert await ask(asking, 200) == 5
    assert broken == ["/list"] * 3 + ["/other"] * 3 + ["/third"] * 3


async def test_it_is_asked_as_it_was_the_first_time_and_only_once(
    portals: "Portals", fetcher: Callable[..., Fetcher], silent: Callable[..., Say]
) -> None:
    portals.answers = [httpx2.Response(200, content=b"{}")]
    async with fetcher() as asking:
        await asking.post_json(f"https://{HOST}/question", {"page": 1})
        portals.answers = [silent(60)]
        assert await ask(asking, 50) == 10
        with pytest.raises(NoAnswerError, match="10 requests in a row"):
            await asking.fetch(URL)
    first, *_, last = portals.calls
    assert [call.url.path for call in portals.calls].count("/question") == 2
    assert (last.method, last.url, last.content) == ("POST", first.url, b'{"page":1}')
    assert last.headers == first.headers
    assert HALF_AN_HOUR <= portals.clock.now <= FORTY_MINUTES


async def test_the_smallest_answer_is_asked_again(
    fetcher: Callable[..., Fetcher], broken: list[str]
) -> None:
    async with fetcher() as asking:
        for path in ("large?size=5000", "small?size=5", "middle?size=50"):
            await asking.fetch(f"https://{HOST}/{path}")
        assert await ask(asking, 11) == 11
    assert broken == ["/large", "/small", "/middle", "/small"]


@pytest.mark.parametrize("status", [429, 413])
async def test_what_is_no_good_question_is_not_asked_again(
    portals: "Portals", fetcher: Callable[..., Fetcher], silent: Callable[..., Say], status: int
) -> None:
    """A 429, and a file that is over the limit: nobody knows how large it is."""
    portals.answers = [httpx2.Response(200 if status == 413 else status, content=b"x" * 99)]
    async with fetcher(max_body_bytes=50 if status == 413 else 500) as asking:
        await asking.fetch(f"https://{HOST}/list")
        sent, portals.answers = len(portals.calls), [silent(60)]
        assert await ask(asking, 50) == 10
    assert len(portals.calls) == sent + 30


async def test_a_refusal_of_that_question_closes_the_host(
    portals: "Portals", fetcher: Callable[..., Fetcher], silent: Callable[..., Say]
) -> None:
    dead, asked = silent(60), 0

    def say(request: httpx2.Request) -> httpx2.Response:
        nonlocal asked
        if request.url.path.startswith("/docs"):
            return dead(request)
        asked += 1
        return httpx2.Response(200 if asked == 1 else 403)

    portals.answers = [say]
    async with fetcher() as asking:
        await asking.fetch(f"https://{HOST}/list")
        with pytest.raises(HostClosedError, match="403"):
            await ask(asking, 50)
    assert asked == 2


@pytest.mark.parametrize("places", [1, 2])
@pytest.mark.parametrize(("documents", "questions"), [(14, 1), (200, 2)])
async def test_requests_side_by_side_ask_it_once(
    portals: "Portals",
    fetcher: Callable[..., Fetcher],
    broken: list[str],
    monkeypatch: pytest.MonkeyPatch,
    places: int,
    documents: int,
    questions: int,
) -> None:
    answer = portals.handle

    async def while_others_wait(request: httpx2.Request) -> httpx2.Response:
        for _ in range(5):
            await asyncio.sleep(0)
        return await answer(request)

    monkeypatch.setattr(portals, "handle", while_others_wait)
    async with fetcher(max_concurrency=places) as asking:
        await asking.fetch(f"https://{HOST}/list")
        numbers = iter(range(documents))

        async def one_after_the_other() -> None:
            for number in numbers:
                await asking.fetch(f"{URL}/{number}")

        async with asyncio.timeout(10):
            ended = await asyncio.gather(
                *(one_after_the_other() for _ in range(4)), return_exceptions=True
            )
    assert broken == ["/list"] * (1 + questions)
    given_up = [isinstance(one, NoAnswerError) for one in ended]
    assert given_up == [documents == 200] * 4


async def test_when_it_gives_no_answer_the_others_do_not_ask_it_too(
    portals: "Portals", fetcher: Callable[..., Fetcher], silent: Callable[..., Say]
) -> None:
    async with fetcher() as asking:
        await asking.fetch(f"https://{HOST}/list")
        portals.answers = [silent(60)]
        async with asyncio.timeout(10):
            ended = await asyncio.gather(
                *(ask(asking, 100) for _ in range(4)), return_exceptions=True
            )
    assert all(isinstance(number, int) and number < 100 for number in ended)
    assert [call.url.path for call in portals.calls].count("/list") == 2


@pytest.mark.parametrize("moved", [False, True])
async def test_an_address_of_an_earlier_run_gets_our_key_only_when_we_chose_it(
    portals: "Portals", policy: Policy, silent: Callable[..., Say], moved: bool
) -> None:
    """As for any request: after a redirect the portal chose the address."""
    keyed = "api.example.test"  # a made-up key goes to a test's address only
    asking = Fetcher(
        {keyed: policy(bearer_setting="uk_fca_handbook_api_key")},
        portals.store,
        transport=httpx2.MockTransport(portals.handle),
        clock=portals.clock,
        rng=lambda: 1.0,
        metrics=portals.metrics,
        settings=Settings(
            _env_file=None, uk_fca_handbook_api_key=SecretStr("MADE-UP-KEY.0123456789")
        ),
        silence=RUN_SILENCE,
    )
    old = f"https://{keyed}/old"
    asking.answered_before(old, f"https://{keyed}/new" if moved else old, 9)
    asking.answered_before("https://gone.example/x", "https://gone.example/x", 1)
    portals.answers = [silent(60)]
    async with asking:
        assert await ask(asking, 50, f"https://{keyed}/docs") == 10
    last = portals.calls[-1]
    assert last.url.path == ("/new" if moved else "/old")
    assert ("Authorization" in last.headers) is not moved


# --- the count itself ------------------------------------------------------------------ #


def test_time_that_two_requests_waited_together_counts_once() -> None:
    silences = Silences(RUN_SILENCE)
    for start in range(0, 1500, 300):
        for _ in range(2):  # two at a time, of five minutes each
            silences.unanswered(HOST, start, start + 300, "ReadTimeout")
    silences.check(HOST)  # ten requests, and 25 minutes
    silences.unanswered(HOST, 1500, 1800, "ReadTimeout")
    with pytest.raises(NoAnswerError, match="11 requests in a row, which took 30 minutes"):
        silences.check(HOST)


def test_only_the_time_after_an_answer_counts() -> None:
    """A request that was on its way when another one got its answer."""
    silences = Silences(SilenceLimit(requests=1, seconds=100))
    silences.answered(HOST, 950)
    silences.unanswered(HOST, 0, 1000, "ReadTimeout")
    silences.check(HOST)
    silences.unanswered(HOST, 1000, 1050, "ReadTimeout")
    with pytest.raises(NoAnswerError):
        silences.check(HOST)
    silences.answered(HOST, 1060)  # one that was still on its way
    silences.check(HOST)


def test_time_between_the_requests_does_not_count() -> None:
    """What a run does with its other documents is no time lost to this host."""
    silences = Silences(RUN_SILENCE)
    for start in range(0, 40_000, 4000):
        silences.unanswered(HOST, start, start + 10, "HTTP 500")
    silences.check(HOST)


def test_the_last_error_is_one_short_line() -> None:
    silences = Silences(SilenceLimit(requests=1, seconds=0))
    silences.unanswered(HOST, 0, 1, "HTTP 500\n  " + "x" * 5000)
    with pytest.raises(NoAnswerError) as caught:
        silences.check(HOST)
    assert "HTTP 500 xxx" in str(caught.value)
    assert len(str(caught.value)) < 400


def test_an_ordinary_answer_during_the_question_leaves_nothing_to_note() -> None:
    silences = Silences(SilenceLimit(requests=1, seconds=0, times=2))
    silences.unanswered(HOST, 0, 1, "HTTP 500")
    silences.answered(HOST, 2)  # a request that was still on its way
    silences.still_there(HOST, 3)
    silences.unanswered(HOST, 4, 5, "HTTP 500")
    assert silences.at_the_limit(HOST) and not silences.for_the_last_time(HOST)
    silences.still_there(HOST, 6)
    silences.check(HOST)
    silences.unanswered(HOST, 7, 8, "HTTP 500")
    assert silences.at_the_limit(HOST) and silences.for_the_last_time(HOST)
    with pytest.raises(NoAnswerError, match=r"2 requests in a row.* another address once\."):
        silences.check(HOST)

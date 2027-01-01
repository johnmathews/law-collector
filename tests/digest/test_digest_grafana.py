"""The alerts of a day from Grafana, and every way in which they can be missing."""

import contextvars
import json
import logging
from datetime import timedelta
from typing import TYPE_CHECKING

import httpx2
import pytest

from lawc.digest import grafana as module
from lawc.digest.facts import Alerts
from lawc.digest.grafana import read_alerts

if TYPE_CHECKING:
    from tests.digest.digest_helpers import AT, GRAFANA, SINCE, Grafana
else:  # pytest puts this folder on the path, not the repository
    from digest_helpers import AT, GRAFANA, SINCE, Grafana

HOUR = timedelta(hours=1)
HELD = "law-collector: run held for review"


async def read(grafana: Grafana, now_after: timedelta = timedelta()) -> Alerts:
    return await read_alerts(
        GRAFANA, SINCE, AT, now=AT + now_after, transport=grafana.transport(), pause=0
    )


async def test_an_alert_has_its_start_and_its_end(grafana: Grafana) -> None:
    grafana.change(HELD, "Pending", AT - 6 * HOUR, source="nl_bwb")
    grafana.change(HELD, "Alerting", AT - 5 * HOUR, source="nl_bwb")
    grafana.change(HELD, "Normal", AT - 2 * HOUR, source="nl_bwb")
    found = await read(grafana)
    assert found.gap is None
    (alert,) = found.found
    assert (alert.rule, alert.labels["source"], alert.times) == (HELD, "nl_bwb", 1)
    assert (alert.began, alert.ended) == (AT - 5 * HOUR, AT - 2 * HOUR)


async def test_an_alert_that_fired_twice_is_there_once(grafana: Grafana) -> None:
    for hours in (9, 5):
        grafana.change(HELD, "Alerting", AT - hours * HOUR, source="a")
        grafana.change(HELD, "Normal (Updated)", AT - (hours - 1) * HOUR, source="a")
    grafana.change(HELD, "Alerting (NoData)", AT - 3 * HOUR, source="b")
    (first, other) = (await read(grafana, timedelta(days=9))).found
    assert (first.times, first.began, first.ended) == (2, AT - 9 * HOUR, AT - 4 * HOUR)
    assert (other.labels["source"], other.ended) == ("b", None)


async def test_an_alert_that_stays_while_there_is_no_figure_has_not_ended(grafana: Grafana) -> None:
    grafana.change(HELD, "Alerting", AT - 5 * HOUR, source="a")
    grafana.change(HELD, "Alerting (NoData, KeepLast)", AT - 4 * HOUR, source="a")
    grafana.change(HELD, "Normal (NoData, KeepLast)", AT - 4 * HOUR, source="b")
    (alert,) = (await read(grafana, timedelta(days=9))).found
    assert (alert.labels["source"], alert.times, alert.ended) == ("a", 1, None)


async def test_what_never_fired_and_what_is_not_ours_is_left_out(grafana: Grafana) -> None:
    grafana.change(HELD, "Pending", AT - 5 * HOUR)
    grafana.change(HELD, "Normal", AT - 4 * HOUR)
    grafana.change("Disk full", "Alerting", AT - 3 * HOUR, folder="Storage", hostname="nas")
    grafana.change(HELD, "Alerting", AT + HOUR, source="later")
    grafana.change(HELD, "Alerting", SINCE - 2 * HOUR, source="older")
    grafana.change(HELD, "Normal", SINCE - HOUR, source="older")
    assert await read(grafana) == Alerts()


async def test_an_alert_about_our_server_in_another_folder_is_ours(grafana: Grafana) -> None:
    grafana.change(
        "Scrape target down",
        "Alerting",
        AT - HOUR,
        folder="Containers",
        hostname="law-collector",
        instance="10.0.0.1:9100",
    )
    grafana.fires(
        "Scrape target down",
        AT - HOUR,
        folder="Containers",
        hostname="law-collector",
        instance="10.0.0.1:9100",
    )
    (alert,) = (await read(grafana)).found
    assert (alert.rule, alert.ended) == ("Scrape target down", None)


async def test_an_alert_older_than_the_history_is_there(grafana: Grafana) -> None:
    grafana.fires(HELD, AT - timedelta(days=40), source="nl_bwb")
    (alert,) = (await read(grafana)).found
    assert (alert.began, alert.ended) == (AT - timedelta(days=40), None)


async def test_what_fires_now_decides_whether_an_alert_ended(grafana: Grafana) -> None:
    # Its rule was removed while it fired, so the history has no end.
    grafana.change(HELD, "Alerting", AT - 5 * HOUR, source="nl_bwb")
    assert (await read(grafana)).found[0].ended == AT
    # For a day long ago, what fires now says nothing.
    assert (await read(grafana, timedelta(days=3))).found[0].ended is None


async def test_an_alert_that_began_after_the_period_is_left_out(grafana: Grafana) -> None:
    grafana.fires(HELD, AT + HOUR, source="nl_bwb")
    assert (await read(grafana, 2 * HOUR)).found == ()


@pytest.mark.parametrize("status", [401, 404, 500, 302])
async def test_a_grafana_that_refuses_is_named_after_some_tries(
    grafana: Grafana, status: int
) -> None:
    grafana.status = status
    assert await read(grafana) == Alerts(gap=module.SILENT)
    assert len(grafana.requests) == module.TRIES


async def test_a_grafana_that_is_back_at_the_second_try_is_read(grafana: Grafana) -> None:
    calls = []

    def answer(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        if len(calls) == 1:
            raise httpx2.ConnectError("refused by 10.0.0.1")
        return grafana.answer(request)

    transport = httpx2.MockTransport(answer)
    assert await read_alerts(GRAFANA, SINCE, AT, now=AT, transport=transport, pause=0) == Alerts()


async def test_the_address_is_in_no_log(grafana: Grafana, caplog: pytest.LogCaptureFixture) -> None:
    def refuse(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError(f"no answer from {request.url}")

    transport = httpx2.MockTransport(refuse)
    found = await read_alerts(GRAFANA, SINCE, AT, now=AT, transport=transport, pause=0)
    assert found.gap == module.SILENT
    ours = [record.getMessage() for record in caplog.records if record.name == "lawc.digest"]
    assert len(ours) == module.TRIES and not any("grafana.example" in line for line in ours)


async def test_the_client_says_nothing_about_grafana_and_the_rest_as_before(
    grafana: Grafana, caplog: pytest.LogCaptureFixture
) -> None:
    client = logging.getLogger("httpx2")

    def answer(request: httpx2.Request) -> httpx2.Response:
        contextvars.Context().run(client.info, "a run that collects at the same time")
        return grafana.answer(request)

    with caplog.at_level(logging.INFO, logger="httpx2"):
        transport = httpx2.MockTransport(answer)
        await read_alerts(GRAFANA, SINCE, AT, now=AT, transport=transport, pause=0)
        client.info("later")
    said = [record.getMessage() for record in caplog.records if record.name == "httpx2"]
    assert said == ["a run that collects at the same time"] * 2 + ["later"]


async def test_an_address_with_a_password_is_not_used(grafana: Grafana) -> None:
    url = GRAFANA.replace("://", "://someone:secret@")
    found = await read_alerts(url, SINCE, AT, now=AT, transport=grafana.transport(), pause=0)
    assert found == Alerts(gap=module.SIGN_IN) and not grafana.requests


@pytest.mark.parametrize("history", [{}, "", None, {"message": "no"}, [{}]])
async def test_a_history_of_another_shape_is_not_a_quiet_day(
    grafana: Grafana, history: object
) -> None:
    def answer(request: httpx2.Request) -> httpx2.Response:
        if request.url.path == "/api/annotations":
            return httpx2.Response(200, json=history)
        return grafana.answer(request)

    transport = httpx2.MockTransport(answer)
    found = await read_alerts(GRAFANA, SINCE, AT, now=AT, transport=transport, pause=0)
    assert found == Alerts(gap=module.UNREADABLE)


@pytest.mark.parametrize("body", [b"<html>login</html>", b"[]", b'{"data": {}}', b"[1]", b"null"])
async def test_an_answer_of_another_shape_is_not_a_quiet_day(body: bytes) -> None:
    transport = httpx2.MockTransport(lambda _: httpx2.Response(200, content=body))
    found = await read_alerts(GRAFANA, SINCE, AT, now=AT, transport=transport, pause=0)
    assert found == Alerts(gap=module.UNREADABLE)


async def test_an_answer_that_is_too_long_is_not_read(
    grafana: Grafana, monkeypatch: pytest.MonkeyPatch
) -> None:
    grafana.change(HELD, "Alerting", AT - HOUR)
    monkeypatch.setattr(module, "MAX_BYTES", 50)
    assert len(json.dumps(grafana.changes)) > 50
    assert (await read(grafana)).gap == module.UNREADABLE


async def test_a_history_that_was_cut_off_is_named(
    grafana: Grafana, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(module, "LIMIT", 2)
    grafana.change(HELD, "Alerting", AT - 2 * HOUR, source="a")
    grafana.change(HELD, "Normal", AT - HOUR, source="a")
    found = await read(grafana)
    assert (found.gap, len(found.found)) == (module.CUT, 1)


async def test_a_grafana_without_our_rules_is_not_a_quiet_day(grafana: Grafana) -> None:
    grafana.rules.clear()
    assert (await read(grafana)).gap == module.NO_RULES


async def test_a_rule_that_grafana_cannot_check_is_named(grafana: Grafana) -> None:
    # With Prometheus away every rule keeps its last state, which looks like a quiet day.
    grafana.rule("law-collector: source blocked", health="error")
    grafana.rule("Somebody else's", folder="Storage", health="error")
    assert "could not check 1 alert rule," in ((await read(grafana)).gap or "")


async def test_without_an_address_nothing_is_asked() -> None:
    assert await read_alerts("", SINCE, AT) == Alerts(gap=module.NO_ADDRESS)

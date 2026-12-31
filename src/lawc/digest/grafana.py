"""The alerts of a day, from Grafana's own history (docs/daily-email.md section 3).

Two reads: the history of every alert's changes of state, and the rules with what fires now.
Grafana lets a visitor on the home network read both without a key. Whatever goes wrong becomes
`Alerts.gap`, a sentence for the email: a Grafana that is silent never reads as a day without
alerts. The gap holds no address and no text from the answer.
"""

import asyncio
import json
import logging
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2

from lawc.digest.facts import AlertFact, Alerts

log = logging.getLogger("lawc.digest")

PROJECT = "law-collector"
"""The folder of our alert rules, and the `hostname` of our server in everyone else's."""
HISTORY = timedelta(days=14)
"""How far back the history is read, for alerts that began before the period."""
LIMIT = 5_000
"""Changes of state asked for: twelve days in December 2026 had 278."""
MAX_BYTES = 8_000_000
"""An answer above this is not read. The rules took 326 kB on 2026-12-31."""
TIMEOUT_SECONDS = 20.0
TRIES = 3
PAUSE_SECONDS = 20.0
LIVE = timedelta(hours=6)
"""The rules say what fires now, so they are asked only when `at` is about now."""

NO_ADDRESS = "no address of Grafana is set, so alerts are missing here"
SILENT = "Grafana did not answer, so alerts are missing here"
SIGN_IN = "Grafana's address has a user name in it, so it is not used and alerts are missing here"
UNREADABLE = "Grafana's answer could not be read, so alerts are missing here"
NO_RULES = "Grafana has none of our alert rules, so alerts are missing here"
CUT = "Grafana's history was too long to read whole, so alerts can be missing here"

_quieted: ContextVar[bool] = ContextVar("lawc_digest_quieted", default=False)

Key = tuple[str, frozenset[tuple[str, str]]]


class _UnreadableError(Exception):
    """An answer that is not what Grafana's API gives."""


@dataclass(slots=True)
class _Firing:
    """One time that an alert fired."""

    began: datetime
    ended: datetime | None = None


def _said(record: logging.LogRecord) -> bool:
    return not _quieted.get()


@contextmanager
def _quiet() -> Iterator[None]:
    """httpx2 logs each address that it asks. Grafana's stays out of the log; a run that collects
    at the same time is another task, and its lines stay."""
    client = logging.getLogger("httpx2")
    client.addFilter(_said)
    token = _quieted.set(True)
    try:
        yield
    finally:
        _quieted.reset(token)


def _moment(milliseconds: float) -> datetime:
    return datetime.fromtimestamp(milliseconds / 1000, UTC)


def _ours(labels: Mapping[str, str]) -> bool:
    return PROJECT in (labels.get("grafana_folder"), labels.get("hostname"))


def _key(rule: str, labels: Mapping[str, str]) -> Key:
    """The history writes `:` in a label's value as `_`, and the rules do not. Grafana's own
    labels (`__...__`) are in the rules only."""
    kept = (
        (name, value.replace(":", "_"))
        for name, value in labels.items()
        if name != "alertname" and not name.startswith("__")
    )
    return rule, frozenset(kept)


async def _get(client: httpx2.AsyncClient, path: str, params: Mapping[str, str]) -> Any:
    async with (
        asyncio.timeout(TIMEOUT_SECONDS),
        client.stream("GET", path, params=dict(params)) as answer,
    ):
        answer.raise_for_status()
        body = bytearray()
        async for part in answer.aiter_bytes():
            body += part
            if len(body) > MAX_BYTES:
                raise _UnreadableError
    try:
        return json.loads(body)
    except ValueError:
        raise _UnreadableError from None


def _firings(history: Iterable[Mapping[str, Any]], at: datetime) -> dict[Key, list[_Firing]]:
    """Every time one of our alerts fired. `Alerting (NoData)` is firing; `Pending` is not."""
    found: dict[Key, list[_Firing]] = {}
    for change in sorted(history, key=lambda change: (change["time"], change["id"])):
        labels = dict(tag.split(":", 1) for tag in change["tags"] if ":" in tag)
        when = _moment(change["time"])
        if when > at or not _ours(labels):
            continue
        times = found.setdefault(_key(change["alertName"], labels), [])
        open_ = times[-1] if times and times[-1].ended is None else None
        firing = change["newState"].startswith("Alerting")
        if firing and open_ is None:
            times.append(_Firing(when))
        elif not firing and open_ is not None:
            open_.ended = when
    return found


def _our_rules(answer: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The rules in our folder, and those elsewhere that have an alert about our server."""
    return [
        rule
        for group in answer["data"]["groups"]
        for rule in group["rules"]
        if group["file"] == PROJECT or any(_ours(a["labels"]) for a in rule.get("alerts") or ())
    ]


def _fire_now(rules: Iterable[Mapping[str, Any]]) -> dict[Key, datetime]:
    return {
        _key(rule["name"], alert["labels"]): datetime.fromisoformat(alert["activeAt"])
        for rule in rules
        for alert in rule.get("alerts") or ()
        if alert["state"].startswith("Alerting") and _ours(alert["labels"])
    }


def _reconcile(found: dict[Key, list[_Firing]], now: Mapping[Key, datetime], at: datetime) -> None:
    """What fires now decides: an alert older than the history is added, and one whose end the
    history does not have (its rule was removed) has ended."""
    for key, times in found.items():
        if times and times[-1].ended is None and key not in now:
            times[-1].ended = at
    for key, began in now.items():
        times = found.setdefault(key, [])
        if began <= at and not any(firing.ended is None for firing in times):
            times.append(_Firing(began))


def _alerts(found: Mapping[Key, list[_Firing]], since: datetime) -> tuple[AlertFact, ...]:
    alerts = []
    for (rule, labels), times in found.items():
        recent = [firing for firing in times if firing.ended is None or firing.ended > since]
        if recent:
            fact = AlertFact(rule, dict(labels), recent[0].began, recent[-1].ended, len(recent))
            alerts.append(fact)
    return tuple(sorted(alerts, key=lambda alert: (alert.began, alert.rule)))


async def _read(client: httpx2.AsyncClient, since: datetime, at: datetime, *, live: bool) -> Alerts:
    history = await _get(
        client,
        "/api/annotations",
        {
            "type": "alert",
            "from": str(int((since - HISTORY).timestamp() * 1000)),
            "to": str(int(at.timestamp() * 1000)),
            "limit": str(LIMIT),
        },
    )
    rules = await _get(client, "/api/prometheus/grafana/api/v1/rules", {})
    try:
        if not isinstance(history, list):
            raise _UnreadableError  # `{}` would read as a day without alerts
        found = _firings(history, at)
        ours = _our_rules(rules)
        if live:
            _reconcile(found, _fire_now(ours), at)
        failing = sum(rule.get("health") == "error" for rule in ours) if live else 0
    except (LookupError, TypeError, ValueError, AttributeError) as error:
        raise _UnreadableError from error
    gap = None
    if not any(rule["name"].startswith(f"{PROJECT}:") for rule in ours):
        gap = NO_RULES
    elif len(history) >= LIMIT:
        gap = CUT
    elif failing:
        some = "1 alert rule" if failing == 1 else f"{failing} alert rules"
        gap = f"Grafana could not check {some}, so alerts can be missing here"
    return Alerts(_alerts(found, since), gap)


async def read_alerts(
    url: str,
    since: datetime,
    at: datetime,
    *,
    now: datetime | None = None,
    transport: httpx2.AsyncBaseTransport | None = None,
    pause: float = PAUSE_SECONDS,
) -> Alerts:
    """The alerts about law-collector that fired between `since` and `at`, each once.

    It tries a few times: a Grafana that restarts is back in seconds."""
    if not url:
        return Alerts(gap=NO_ADDRESS)
    if "@" in url:
        return Alerts(gap=SIGN_IN)
    live = (now or datetime.now(UTC)) - at < LIVE
    gap = SILENT
    client = httpx2.AsyncClient(
        base_url=url.rstrip("/"),
        transport=transport,
        timeout=TIMEOUT_SECONDS,
        follow_redirects=False,
        headers={"User-Agent": PROJECT, "Accept": "application/json"},
    )
    with _quiet():
        async with client:
            for attempt in range(TRIES):
                if attempt:
                    await asyncio.sleep(pause)
                try:
                    return await _read(client, since, at, live=live)
                except _UnreadableError:
                    gap = UNREADABLE
                except (httpx2.HTTPError, httpx2.InvalidURL, TimeoutError, OSError) as error:
                    gap = SILENT
                    # The type only: the message can hold the address.
                    log.warning("Grafana did not answer the daily email: %s", type(error).__name__)
    return Alerts(gap=gap)

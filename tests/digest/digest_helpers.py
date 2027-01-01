"""What the daily email's tests share: a moment, facts by hand, and a Grafana that is scripted."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import httpx2

from lawc.db.models import RunKind, RunStatus, RunVerdict
from lawc.digest.facts import AMSTERDAM, AlertFact, Alerts, Facts, RunFact, SourceInfo

AT = datetime(2026, 12, 29, 11, 0, tzinfo=AMSTERDAM)
SINCE = AT - timedelta(days=1)
HOST = "portal.example.test"
GRAFANA = "http://grafana.example.test"
HOUR = timedelta(hours=1)


def run(number: int, verdict: RunVerdict | None, ago: float, **more: Any) -> RunFact:
    """A daily run that ended `ago` hours before the email."""
    ended = AT - ago * HOUR
    values: dict[str, Any] = {
        "source": "daily",
        "kind": RunKind.SCHEDULED,
        "status": RunStatus.SUCCEEDED,
        "reason": None,
        "ended": ended,
        "published": ended if verdict is RunVerdict.PUBLISHABLE else None,
    }
    return RunFact(id=number, verdict=verdict, **values | more)


def facts(*runs: RunFact, alerts: tuple[AlertFact, ...] = (), **more: Any) -> Facts:
    values: dict[str, Any] = {
        "since": SINCE,
        "at": AT,
        "sources": (SourceInfo("daily", "Dutch laws", (HOST,)), SourceInfo("eu", "EU law")),
        "scheduled": frozenset({"daily"}),
        "healer_enabled": True,
    }
    return Facts(runs=runs, alerts=Alerts(alerts), **values | more)


def alert(rule: str, began: float, ended: float | None = None, **labels: str) -> AlertFact:
    end = None if ended is None else AT - ended * HOUR
    return AlertFact(f"law-collector: {rule}", labels, AT - began * HOUR, end)


def _tag(value: str) -> str:
    return value.replace(":", "_")


@dataclass
class Grafana:
    """Grafana's two answers, in the shape that the home server's gave on 2026-12-31."""

    changes: list[dict[str, Any]] = field(default_factory=list)
    rules: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    status: int = 200
    requests: list[httpx2.Request] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.rule("law-collector: run quarantined")

    def rule(self, name: str, folder: str = "law-collector", health: str = "ok") -> dict[str, Any]:
        new = {"name": name, "health": health, "alerts": []}
        return self.rules.setdefault((folder, name), new)

    def change(
        self, rule: str, state: str, when: datetime, folder: str = "law-collector", **labels: str
    ) -> None:
        """A change of state in the history."""
        every = {"alertname": rule, "grafana_folder": folder, **labels}
        self.changes.append(
            {
                "id": len(self.changes) + 1,
                "alertName": rule,
                "prevState": "Normal",
                "newState": state,
                "time": int(when.timestamp() * 1000),
                "text": f"{rule} {{...}}",
                "tags": [f"{name}:{_tag(value)}" for name, value in every.items()],
            }
        )

    def fires(
        self, rule: str, since: datetime, folder: str = "law-collector", **labels: str
    ) -> None:
        """An alert that fires now, in the rules' answer only."""
        every = {"alertname": rule, "grafana_folder": folder, "__grafana_receiver__": "x", **labels}
        alert = {"labels": every, "state": "Alerting", "activeAt": since.isoformat()}
        self.rule(rule, folder)["alerts"].append(alert)

    def answer(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        if self.status != 200:
            return httpx2.Response(self.status, text="no")
        if request.url.path == "/api/annotations":
            return httpx2.Response(200, json=self.changes)
        groups = [{"file": folder, "rules": [rule]} for (folder, _), rule in self.rules.items()]
        return httpx2.Response(200, json={"status": "success", "data": {"groups": groups}})

    def transport(self) -> httpx2.MockTransport:
        return httpx2.MockTransport(self.answer)

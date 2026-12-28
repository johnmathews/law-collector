"""The Grafana files in `deploy/grafana/`: the alert rules the plan asks for, notification
text that survives a Prometheus outage, and only metrics that docs/health.md lists.

The annotation rules come from the home server's own alerting (its grafana-alerting doc,
"Notification text"): when Prometheus cannot be reached, `$values` is empty, and an
unguarded `$values.A.Value` sends the raw template text to the phone.
"""

import json
import re
from pathlib import Path
from typing import Any

import pytest
from prometheus_client import CollectorRegistry

from lawc.health import HealthMetrics
from lawc.runs.rates_metrics import LONG_PAUSE_SECONDS

ROOT = Path(__file__).resolve().parents[2]
GRAFANA = ROOT / "deploy" / "grafana"
ALERTS = GRAFANA / "alerts"
DASHBOARDS = GRAFANA / "dashboards"
HEALTH_DOC = ROOT / "docs" / "health.md"
METRIC = re.compile(r"\blawc_[a-z0-9_]*[a-z0-9]")
# The home server's Prometheus adds these to every series. A metric's own label of the same
# name arrives as `exported_<name>`, so `by (host)` groups by the server.
SCRAPE_LABELS = {"host", "hostname", "instance", "job", "role"}
REQUIRED_RULES = {
    "law-collector: source stale",
    "law-collector: source blocked",
    "law-collector: portal closed",
    "law-collector: portal asked for a long pause",
    "law-collector: trial of a rate finished",
    "law-collector: run quarantined",
    "law-collector: incident unhealed",
    "law-collector: agent budget exhausted",
}


def _load(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def _rule_files() -> list[Path]:
    return sorted(ALERTS.glob("*.json"))


def _rules() -> list[dict[str, Any]]:
    return [
        rule for path in _rule_files() for group in _load(path)["groups"] for rule in group["rules"]
    ]


def _queries(rule: dict[str, Any]) -> list[str]:
    return [str(d["model"]["expr"]) for d in rule["data"] if "expr" in d["model"]]


def _dashboard_queries() -> list[str]:
    queries = []
    for path in sorted(DASHBOARDS.glob("*.json")):
        for panel in _load(path)["panels"]:
            queries += [str(target["expr"]) for target in panel.get("targets", [])]
    return queries


def _documented() -> set[str]:
    return set(METRIC.findall(HEALTH_DOC.read_text(encoding="utf-8")))


def _exposed() -> set[str]:
    """The sample names HealthMetrics exposes (a counter's carry `_total`)."""
    registry = CollectorRegistry()
    HealthMetrics(registry)
    names = set()
    for family in registry.collect():
        names.add(f"{family.name}_total" if family.type == "counter" else family.name)
    return names


def test_there_are_rule_files_and_a_dashboard() -> None:
    assert _rule_files(), "no alert rules in deploy/grafana/alerts/"
    assert sorted(DASHBOARDS.glob("*.json")), "no dashboard in deploy/grafana/dashboards/"


def test_every_rule_the_plan_asks_for_exists_once() -> None:
    titles = [rule["title"] for rule in _rules()]
    assert set(titles) >= REQUIRED_RULES
    assert len(titles) == len(set(titles))
    uids = [rule["uid"] for rule in _rules()]
    assert len(uids) == len(set(uids))
    assert all(len(uid) <= 40 for uid in uids)


def test_the_files_are_in_the_provisioning_format() -> None:
    for path in _rule_files():
        data = _load(path)
        assert data["apiVersion"] == 1, path.name
        for group in data["groups"]:
            assert {"orgId", "name", "folder", "interval", "rules"} <= set(group), path.name


@pytest.mark.parametrize("title", sorted(REQUIRED_RULES))
def test_each_rule_is_complete(title: str) -> None:
    (rule,) = [r for r in _rules() if r["title"] == title]
    refs = {d["refId"] for d in rule["data"]}
    assert rule["condition"] in refs
    assert _queries(rule), f"{title}: no Prometheus query"
    assert rule["notification_settings"]["receiver"] == "Pushover"
    assert rule["noDataState"] in {"OK", "NoData", "Alerting", "KeepLast"}
    assert rule["execErrState"] in {"Error", "Alerting", "KeepLast", "OK"}
    assert rule["annotations"]["summary"]
    assert rule["annotations"]["description"]


def test_no_rule_or_panel_reads_a_label_that_the_scrape_sets() -> None:
    queries = [*_dashboard_queries(), *(query for rule in _rules() for query in _queries(rule))]
    grouped = {
        label.strip()
        for query in queries
        for labels in re.findall(r"\b(?:by|on)\s*\(([^)]*)\)", query)
        for label in labels.split(",")
    }
    assert "source" in grouped
    assert not grouped & SCRAPE_LABELS
    for title, key, text in _annotations():
        named = set(re.findall(r"\$labels\.(\w+)", text))
        assert not named & SCRAPE_LABELS, f"{title} [{key}]"


def test_every_label_in_a_message_is_a_label_of_its_query() -> None:
    """A label that `by (...)` drops reads as nothing in the message."""
    for rule in _rules():
        named = set(re.findall(r"\$labels\.(\w+)", json.dumps(rule["annotations"])))
        kept = {
            label.strip()
            for query in _queries(rule)
            for labels in re.findall(r"\bby\s*\(([^)]*)\)", query)
            for label in labels.split(",")
        }
        assert named <= kept, f"{rule['title']}: {sorted(named - kept)}"


@pytest.mark.parametrize(
    "labels",
    [
        {"host": "the-server", "exported_host": "portal.example"},  # a worker from before W61b
        {"host": "the-server", "portal": "portal.example"},
    ],
)
def test_the_closed_portal_alert_reads_both_names_of_the_label(labels: dict[str, str]) -> None:
    (rule,) = [r for r in _rules() if r["uid"] == "lawc-fetch-host-closed"]
    [query] = _queries(rule)
    quoted = ", ".join(['"(.+)"'] * 4)
    form = rf"max by \(portal\) \(label_replace\(lawc_fetch_host_closed, {quoted}\)\)"
    asked = re.fullmatch(form, query)
    assert asked, query
    target, replacement, source, pattern = asked.groups()
    # As Prometheus does it: without a match the series keeps its labels.
    if found := re.fullmatch(pattern, labels.get(source, "")):
        labels = labels | {target: found.expand(replacement.replace("$", "\\"))}
    assert labels["portal"] == "portal.example"


@pytest.mark.parametrize("uid", ["lawc-fetch-long-pause", "lawc-fetch-trial-result"])
def test_a_missed_reading_does_not_send_a_message_twice(uid: str) -> None:
    """Prometheus drops a series at a failed scrape, and the worker restarts at a deploy."""
    (rule,) = [r for r in _rules() if r["uid"] == uid]
    [query] = _queries(rule)
    assert re.search(r"\(max_over_time\(lawc_fetch_\w+\[10m\]\)\)$", query)


def test_the_long_pause_alert_starts_where_a_run_stops_waiting() -> None:
    (rule,) = [r for r in _rules() if r["uid"] == "lawc-fetch-long-pause"]
    [threshold] = [d["model"] for d in rule["data"] if d["model"].get("type") == "threshold"]
    [condition] = threshold["conditions"]
    assert condition["evaluator"] == {"params": [LONG_PAUSE_SECONDS], "type": "gt"}


def test_every_rule_queries_one_prometheus_data_source() -> None:
    sources = {
        d["datasourceUid"] for rule in _rules() for d in rule["data"] if "expr" in d["model"]
    }
    assert len(sources) == 1, sources


def test_every_metric_a_rule_or_panel_reads_is_documented() -> None:
    read = {name for query in _dashboard_queries() for name in METRIC.findall(query)}
    read |= {name for rule in _rules() for q in _queries(rule) for name in METRIC.findall(q)}
    assert read, "no metrics found in the queries"
    missing = read - _documented()
    assert not missing, f"read but not listed in docs/health.md: {sorted(missing)}"


def test_every_health_metric_read_or_documented_is_exposed() -> None:
    read = {name for query in _dashboard_queries() for name in METRIC.findall(query)}
    read |= {name for rule in _rules() for q in _queries(rule) for name in METRIC.findall(q)}
    health = {name for name in read | _documented() if name.startswith("lawc_health_")}
    assert health - _exposed() == set()
    assert _exposed() <= _documented()


def _annotations() -> list[tuple[str, str, str]]:
    return [(r["title"], key, text) for r in _rules() for key, text in r["annotations"].items()]


@pytest.mark.parametrize(("title", "key", "text"), _annotations())
def test_no_annotation_reads_a_value_unguarded(title: str, key: str, text: str) -> None:
    """Read a value only inside `{{ with $values.X }}…{{ else }}[no data]{{ end }}`."""
    assert not re.search(r"\$values\.\w+\.Value", text), f"{title} [{key}]: wrap it in with/else"
    assert not re.search(r"\$value\b", text), f"{title} [{key}]: use $values.X, not $value"


def test_every_guarded_ref_is_a_query_of_its_rule() -> None:
    for rule in _rules():
        refs = {d["refId"] for d in rule["data"]}
        used = set(
            re.findall(r"\{\{-? ?with \$values\.(\w+) ?-?\}\}", json.dumps(rule["annotations"]))
        )
        assert used <= refs, f"{rule['title']}: {sorted(used - refs)} not in {sorted(refs)}"


def test_the_dashboard_reads_prometheus_through_a_variable() -> None:
    for path in sorted(DASHBOARDS.glob("*.json")):
        dashboard = _load(path)
        assert dashboard["uid"] and dashboard["title"]
        variables = {v["name"]: v for v in dashboard["templating"]["list"]}
        assert variables["datasource"]["type"] == "datasource"
        for panel in dashboard["panels"]:
            if panel["type"] == "row":
                continue
            assert panel["datasource"]["uid"] == "${datasource}", panel["title"]
            assert panel["targets"], panel["title"]

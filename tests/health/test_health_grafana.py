"""The Grafana files in `deploy/grafana/`: the alert rules the plan asks for, notification
text that survives a Prometheus outage, and only metrics that docs/health.md lists.

The annotation rules come from the home server's own alerting (its grafana-alerting doc,
"Notification text"): when Prometheus cannot be reached, `$values` is empty, and an
unguarded `$values.A.Value` sends the raw template text to the phone.
"""

import base64
import json
import re
import time
from pathlib import Path
from typing import Any

import pytest
from prometheus_client import CollectorRegistry, Gauge
from pydantic import SecretStr

from lawc.collectors.registry import Registry
from lawc.config import Settings
from lawc.fetch import HostPolicy
from lawc.healer.metrics import OUTCOME_CODES, READ
from lawc.healer.metrics import STATES as AGENT_STATES
from lawc.health import HealthMetrics
from lawc.health.causes import CAUSES
from lawc.runs import rates_metrics
from lawc.runs.machine_metrics import READ as READ_OF_THE_MACHINE
from lawc.runs.rates_metrics import LONG_PAUSE_SECONDS
from lawc.runs.source_metrics import (
    ALERTED,
    KIND_CODES,
    METRICS,
    PUBLISHED_BEFORE,
    RECENT_RUNS,
    RESULT_CODES,
    RESULTS,
    STATES,
    UNKNOWN,
)

ROOT = Path(__file__).resolve().parents[2]
GRAFANA = ROOT / "deploy" / "grafana"
ALERTS = GRAFANA / "alerts"
DASHBOARDS = GRAFANA / "dashboards"
HEALTH_DOC = ROOT / "docs" / "health.md"
METRIC = re.compile(r"\blawc_[a-z0-9_]*[a-z0-9]")
LAST_RESORT = "lawc_source_copies_since_timestamp_seconds"
# The home server's Prometheus adds these to every series. A metric's own label of the same
# name arrives as `exported_<name>`, so `by (host)` groups by the server.
SCRAPE_LABELS = {"host", "hostname", "instance", "job", "role"}
REQUIRED_RULES = {
    "law-collector: source stale",
    "law-collector: source blocked",
    "law-collector: portal closed",
    "law-collector: portal asked for a long pause",
    "law-collector: trial of a rate finished",
    "law-collector: portals not read",
    "law-collector: portal key ends soon",
    "law-collector: daily copy missed",
    "law-collector: run quarantined",
    "law-collector: known documents missing",
    "law-collector: nothing found for three weekdays",
    "law-collector: start stands still",
    "law-collector: moved on without documents",
    "law-collector: published without documents",
    "law-collector: web page in place of a document",
    "law-collector: incident unhealed",
    "law-collector: agent budget exhausted",
    "law-collector: repair agent at half of its month's money",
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
    # Ten minutes back, so that a missed reading or a deploy does not say "resolved".
    metric = r"max_over_time\(lawc_fetch_host_closed\[10m\]\)"
    form = rf"max by \(portal\) \(label_replace\({metric}, {quoted}\)\)"
    asked = re.fullmatch(form, query)
    assert asked, query
    target, replacement, source, pattern = asked.groups()
    # As Prometheus does it: without a match the series keeps its labels.
    if found := re.fullmatch(pattern, labels.get(source, "")):
        labels = labels | {target: found.expand(replacement.replace("$", "\\"))}
    assert labels["portal"] == "portal.example"


@pytest.mark.parametrize(
    "uid", ["lawc-fetch-long-pause", "lawc-fetch-trial-result", "lawc-fetch-key-ends"]
)
def test_a_missed_reading_does_not_send_a_message_twice(uid: str) -> None:
    """Prometheus drops a series at a failed scrape, and the worker restarts at a deploy."""
    (rule,) = [r for r in _rules() if r["uid"] == uid]
    [query] = _queries(rule)
    assert re.search(r"\(max_over_time\(lawc_fetch_\w+\[10m\]\)\)( - time\(\)\) / 86400)?$", query)


@pytest.mark.parametrize(
    "uid",
    [
        "lawc-fetch-host-closed",
        "lawc-fetch-long-pause",
        "lawc-fetch-trial-result",
        "lawc-fetch-key-ends",
    ],
)
def test_each_portal_has_a_push_of_its_own(uid: str) -> None:
    """Pushover cuts a message at 1,024 characters, and with it the last portals' commands."""
    (rule,) = [r for r in _rules() if r["uid"] == uid]
    grouped = rule["notification_settings"]["group_by"]
    assert grouped == ["grafana_folder", "alertname", "portal"]


def test_old_readings_of_the_portals_send_a_message() -> None:
    """While they are old, no alert can say that a portal closed."""
    (rule,) = [r for r in _rules() if r["uid"] == "lawc-fetch-readings-old"]
    [query] = _queries(rule)
    # The hour remembers the last good reading of a worker that started again since: the metric
    # itself is 0 from its start. No data means that no worker answers.
    metric = "lawc_fetch_portals_read_timestamp_seconds"
    assert query == f"time() - min(max by (what) (max_over_time({metric}[1h])))"
    assert rule["noDataState"] == "Alerting"
    [threshold] = [d["model"] for d in rule["data"] if d["model"].get("type") == "threshold"]
    [condition] = threshold["conditions"]
    assert condition["evaluator"] == {"params": [900], "type": "gt"}


def test_the_long_pause_alert_starts_where_a_run_stops_waiting() -> None:
    (rule,) = [r for r in _rules() if r["uid"] == "lawc-fetch-long-pause"]
    [threshold] = [d["model"] for d in rule["data"] if d["model"].get("type") == "threshold"]
    [condition] = threshold["conditions"]
    assert condition["evaluator"] == {"params": [LONG_PAUSE_SECONDS], "type": "gt"}


@pytest.mark.parametrize(
    ("days", "fires"), [(15, False), (14.01, False), (13.99, True), (13, True), (-2, True)]
)
def test_the_key_alert_fires_from_14_days_before_the_end(days: float, fires: bool) -> None:
    """With the reading that the worker makes of a made-up key, and the rule's own numbers."""
    now = time.time()
    claims = json.dumps({"exp": now + days * 86400}).encode()
    key = f"x.{base64.urlsafe_b64encode(claims).decode().rstrip('=')}.x"
    policy = HostPolicy(accept="*/*", bearer_setting="uk_fca_handbook_api_key")
    settings = Settings(_env_file=None, uk_fca_handbook_api_key=SecretStr(key))
    try:
        rates_metrics.show_key_ends({"api.example.test": policy}, settings)
        [sample] = next(iter(rates_metrics.KEY_END.collect())).samples
    finally:
        rates_metrics.KEY_END.clear()
    (rule,) = [r for r in _rules() if r["uid"] == "lawc-fetch-key-ends"]
    [query] = _queries(rule)
    inner = f"max by (portal, setting, ends) (max_over_time({sample.name}[10m]))"
    assert query == f"({inner} - time()) / 86400"
    assert set(sample.labels) == {"portal", "setting", "ends"}
    left = (sample.value - now) / 86400
    [threshold] = [d["model"] for d in rule["data"] if d["model"].get("type") == "threshold"]
    [condition] = threshold["conditions"]
    assert condition["evaluator"] == {"params": [14], "type": "lt"}
    assert (left < condition["evaluator"]["params"][0]) is fires


def _hours_without_a_copy(last: float | None, since: float | None, now: float) -> float | None:
    """What the query of the rule gives for one source: `last or since`, in hours."""
    shown = last if last is not None else since
    return None if shown is None else (now - shown) / 3600


@pytest.mark.parametrize(
    ("last", "since", "fires"),
    [
        (25.0, None, False),  # today's copy is an hour late: the worker still tries
        (31.0, None, True),  # one day was missed
        (None, 20.0, False),  # a first copy that takes a day
        (None, 31.0, True),  # and one that never comes
        (None, None, False),  # a source that publishes, or never ran
    ],
)
def test_the_copy_alert_fires_after_one_missed_day(
    last: float | None, since: float | None, fires: bool
) -> None:
    """`test_source_metrics.py` shows that the worker gives these figures from the tables."""
    (rule,) = [r for r in _rules() if r["uid"] == "lawc-source-copy-missed"]
    [query] = _queries(rule)
    figures = ("lawc_source_last_copy_timestamp_seconds", LAST_RESORT)
    either = " or ".join(f"max by (source) (max_over_time({name}[10m]))" for name in figures)
    turns = "max by (source) (max_over_time(lawc_source_copy_takes_turns[10m]))"
    assert query == f"(time() - ({either})) / 3600 unless on (source) {turns}"
    [threshold] = [d["model"] for d in rule["data"] if d["model"].get("type") == "threshold"]
    [condition] = threshold["conditions"]
    assert condition["evaluator"] == {"params": [30], "type": "gt"}
    now = 1_800_000_000.0
    hours = _hours_without_a_copy(
        None if last is None else now - last * 3600,
        None if since is None else now - since * 3600,
        now,
    )
    assert (hours is not None and hours > condition["evaluator"]["params"][0]) is fires
    # Without a figure there is no source that keeps copies, which is no problem.
    assert (rule["noDataState"], rule["execErrState"]) == ("OK", "KeepLast")
    # A daily run comes every 24 hours and the worker's own tries end within one, so a copy that
    # was missed shows the same day, and one that is only late does not.
    assert 24 + 1 < condition["evaluator"]["params"][0] < 48


def test_the_copy_alert_says_what_is_lost_and_what_to_do() -> None:
    (rule,) = [r for r in _rules() if r["uid"] == "lawc-source-copy-missed"]
    summary = rule["annotations"]["summary"]
    assert "{{ $labels.source }}" in summary
    assert "lost" in summary
    assert "`lawc run {{ $labels.source }}`" in summary
    assert "docs/operations.md section 2.4" in rule["annotations"]["description"]
    assert rule["notification_settings"]["group_by"] == ["grafana_folder", "alertname", "source"]


def test_a_source_that_is_only_copied_is_never_called_late_or_without_a_run() -> None:
    """Its state stays `none`, and its runs label does not begin with "daily"."""
    for file in (EVERY, ONE):
        for panel in _panels(file):
            assert "no run yet" not in json.dumps(panel), panel["title"]
    [target] = _panel("What needs a look")["targets"]
    assert "copied" not in target["expr"]
    assert re.fullmatch("daily.*", "copied at 06:30") is None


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


def _portal_panels() -> list[dict[str, Any]]:
    """The panels of the row "How fast is each portal asked?"."""
    panels: list[dict[str, Any]] = _load(DASHBOARDS / "law-collector-health.json")["panels"]
    titles = [panel["title"] for panel in panels]
    first = titles.index("How fast is each portal asked?") + 1
    rows = [i for i, panel in enumerate(panels) if panel["type"] == "row" and i >= first]
    return panels[first : rows[0] if rows else None]


def _portal_gauges() -> dict[str, set[str]]:
    """The metrics about the portals and their labels, as the worker exposes them."""
    gauges = [value for value in vars(rates_metrics).values() if isinstance(value, Gauge)]
    pace = {gauge._name: set(gauge._labelnames) for gauge in gauges}
    return pace | {name: set(labels) for name, (_, labels) in METRICS.items()}


def test_the_portals_row_has_a_table_the_days_and_a_graph_per_portal() -> None:
    table, requests, problems, graph = _portal_panels()
    kinds = [panel["type"] for panel in (table, requests, problems, graph)]
    assert kinds == ["table", "barchart", "barchart", "timeseries"]
    assert graph["repeat"] == "portal"
    read = [
        {name for target in panel["targets"] for name in METRIC.findall(target["expr"])}
        for panel in (table, requests, problems, graph)
    ]
    pace = {"lawc_fetch_host_rate", "lawc_fetch_host_reached", "lawc_fetch_host_ceiling"}
    assert read[0] == pace | {
        "lawc_fetch_host_state",
        "lawc_fetch_host_problems",
        "lawc_fetch_host_asked_timestamp_seconds",
    }
    assert read[1] == {"lawc_fetch_host_requests"}
    assert read[2] == {"lawc_fetch_host_problems"}
    assert read[3] == pace


def test_the_portals_row_reads_metrics_and_labels_that_the_worker_exposes() -> None:
    gauges = _portal_gauges()
    for panel in _portal_panels():
        for target in panel["targets"]:
            [name] = METRIC.findall(target["expr"])
            kept = {
                label.strip()
                for labels in re.findall(r"\bby\s*\(([^)]*)\)", target["expr"])
                for label in labels.split(",")
            }
            assert kept, target["expr"]
            assert kept | set(re.findall(r"\{(\w+)=~", target["expr"])) <= gauges[name]


@pytest.mark.parametrize(
    ("state", "shown"),
    [
        ("normal", "✓ normal"),
        ("trial", "● trial"),
        ("half speed until 28 Dec 18:40 CET", "↓ half speed until 28 Dec 18:40 CET"),
        ("80% speed until 28 Dec 18:40 CET", "↓ 80% speed until 28 Dec 18:40 CET"),
        ("paused until 28 Dec 18:40 CET", "‖ paused until 28 Dec 18:40 CET"),
        ("closed", "✕ closed"),
    ],
)
def test_each_state_has_its_sign_and_colour_in_the_table(state: str, shown: str) -> None:
    [column] = [
        override["properties"]
        for override in _portal_panels()[0]["fieldConfig"]["overrides"]
        if override["matcher"]["options"] == "state"
    ]
    [mappings] = [p["value"] for p in column if p["id"] == "mappings"]
    found = []
    for mapping in mappings:
        assert mapping["type"] == "regex"
        pattern, result = mapping["options"]["pattern"], mapping["options"]["result"]
        if match := re.search(pattern, state):
            found.append(match.expand(result["text"].replace("$", "\\")))
            assert result["color"]
    assert found == [shown]


def _properties(panel: dict[str, Any], column: str) -> dict[str, Any]:
    [found] = [
        override["properties"]
        for override in panel["fieldConfig"]["overrides"]
        if override["matcher"]["options"] == column
    ]
    return {each["id"]: each["value"] for each in found}


def test_a_rate_that_nobody_recorded_is_never_shown_as_0() -> None:
    """The rate is an average over slots with requests, so 0 is no rate: nothing was recorded.
    A run on an image from before W61 collects for days without recording a request."""
    said = 'max by (portal) (lawc_fetch_host_reached{portal=~"$portal"}'
    queries = [query for query in _dashboard_queries() if "lawc_fetch_host_reached" in query]
    assert sorted(queries) == sorted([f"{said}) > 0", f"{said}) > 0", f"{said} @ end()) == 0"])
    graph = _portal_panels()[3]
    [nothing] = [t["legendFormat"] for t in graph["targets"] if t["expr"].endswith("== 0")]
    assert "none recorded" in nothing
    hidden = _properties(graph, nothing)  # its name is in the legend, and it draws no line
    assert (hidden["custom.lineWidth"], hidden["custom.fillOpacity"]) == (0, 0)
    assert not graph["fieldConfig"]["defaults"]["custom"].get("spanNulls", False)
    table = _portal_panels()[0]
    assert _properties(table, "reached, 24 hours")["noValue"] == "none recorded"
    for panel in (table, _panel("Its portals", ONE)):
        assert _properties(panel, "last asked")["noValue"] == "none recorded"
    for panel in (table, _portal_panels()[1], graph, _panel("Its portals", ONE)):
        assert "older version" in panel["description"], panel["title"]


def test_the_table_does_not_show_a_low_rate_as_none() -> None:
    """One request in five minutes is 0.2 a minute."""
    [column] = [
        override["properties"]
        for override in _portal_panels()[0]["fieldConfig"]["overrides"]
        if override["matcher"]["options"] == "reached, 24 hours"
    ]
    [[mapping]] = [p["value"] for p in column if p["id"] == "mappings"]
    assert mapping["type"] == "range"
    assert 0 < mapping["options"]["from"] < 0.01
    assert 0.5 <= mapping["options"]["to"] < 1
    assert mapping["options"]["result"]["text"] == "below 1"


def test_the_command_in_a_message_runs_as_it_stands() -> None:
    """The shell reads `<` as a file."""
    for title, key, text in _annotations():
        for command in re.findall(r"`(lawc [^`]+)`", text):
            assert "<" not in command, f"{title} [{key}]"
        assert text.count("lawc release") == text.count("`lawc release"), f"{title} [{key}]"


def test_the_problems_graph_names_every_kind_the_worker_counts() -> None:
    [renamed] = [
        t["options"]["renameByName"]
        for t in _portal_panels()[2]["transformations"]
        if t["id"] == "organize"
    ]
    assert set(rates_metrics._KINDS) <= set(renamed)


def test_the_panels_of_a_dashboard_have_their_own_id_and_place() -> None:
    for path in sorted(DASHBOARDS.glob("*.json")):
        panels = _load(path)["panels"]
        assert len({panel["id"] for panel in panels}) == len(panels)
        taken: set[tuple[int, int]] = set()
        for panel in panels:
            at = panel["gridPos"]
            cells = {
                (x, y)
                for x in range(at["x"], at["x"] + at["w"])
                for y in range(at["y"], at["y"] + at["h"])
            }
            assert not cells & taken, panel["title"]
            taken |= cells


# --- W66: every source, from the tables ------------------------------------------------ #


EVERY, ONE = "law-collector-health.json", "law-collector-source.json"
MACHINE = "law-collector-machine.json"


def _panels(file: str = EVERY) -> list[dict[str, Any]]:
    panels: list[dict[str, Any]] = _load(DASHBOARDS / file)["panels"]
    return panels


def _panel(title: str, file: str = EVERY) -> dict[str, Any]:
    [panel] = [panel for panel in _panels(file) if panel["title"] == title]
    return panel


def _shown(panel: dict[str, Any], column: str) -> dict[str, str]:
    """The text the column shows for each value."""
    [properties] = [
        override["properties"]
        for override in panel["fieldConfig"]["overrides"]
        if override["matcher"]["options"] == column
    ]
    [mappings] = [p["value"] for p in properties if p["id"] == "mappings"]
    return {value: said["text"] for m in mappings for value, said in m["options"].items()}


def test_an_alert_reads_only_figures_of_sources_with_a_schedule() -> None:
    """The others exist for every source: one without a schedule would alert for nothing."""
    read = {name for rule in _rules() for q in _queries(rule) for name in METRIC.findall(q)}
    assert read & set(METRICS) == set(ALERTED)


@pytest.mark.parametrize(
    ("title", "metric", "limit"),
    [
        ("known documents missing", "lawc_source_lacking", 0),
        ("nothing found for three weekdays", "lawc_source_empty_weekdays", 2),
        ("start stands still", "lawc_source_start_timestamp_seconds", 14),
        ("moved on without documents", "lawc_source_never_came_back", 0),
        ("published without documents", "lawc_source_new_failures", 0),
        ("web page in place of a document", "lawc_health_run_web_pages", 0),
        ("text differs from its file", "lawc_source_differing_texts", 0),
        ("texts could not be compared", "lawc_source_uncompared_texts", 0),
        ("unknown names in the files", "lawc_source_unknown_names", 0),
    ],
)
def test_the_alerts_about_a_sources_lists(title: str, metric: str, limit: int) -> None:
    (rule,) = [r for r in _rules() if r["title"] == f"law-collector: {title}"]
    [query] = _queries(rule)
    # Ten minutes back, so that a deploy or a missed reading does not send a message twice.
    assert f"max_over_time({metric}[10m])" in query
    [threshold] = [d["model"] for d in rule["data"] if d["model"].get("type") == "threshold"]
    assert threshold["conditions"][0]["evaluator"] == {"params": [limit], "type": "gt"}
    # A figure that falls only when a text is settled says nothing when it is away: the alert stays
    # as it was, and the daily email does not call it resolved.
    settled = {
        "text differs from its file",
        "texts could not be compared",
        "unknown names in the files",
    }
    assert rule["noDataState"] == ("KeepLast" if title in settled else "OK")
    assert "{{ $labels.source }}" in rule["annotations"]["summary"]


def test_the_alert_of_a_held_run_names_no_reason_that_it_does_not_know() -> None:
    """The figure says that a run is held, and not why. A new source over its first batch is not
    released with `lawc release`, so the message may not say that either."""
    (rule,) = [r for r in _rules() if r["title"] == "law-collector: run held for review"]
    told = rule["annotations"]["summary"]
    assert "threshold" not in told and "lawc release" not in told
    assert "nothing of it is published" in told and "daily email" in told


def test_the_start_alert_comes_well_before_a_dutch_source_loses_days() -> None:
    """Its event files reach 31 days back, and a run reads two days before the start."""
    (rule,) = [r for r in _rules() if r["title"] == "law-collector: start stands still"]
    [query] = _queries(rule)
    assert query.endswith("/ 86400")  # in days
    for key in ("nl_bwb", "nl_op"):
        source = Registry.discover().get(key)
        overlap = source.config.schedule.overlap_hours / 24
        assert 14 + overlap < 31 - 7, key


def test_every_figure_of_the_sources_is_documented_and_read_by_a_panel() -> None:
    assert set(METRICS) <= _documented()
    assert set(METRICS) <= {n for query in _dashboard_queries() for n in METRIC.findall(query)}


def _labels(text: str) -> set[str]:
    return {label.strip() for label in text.split(",")}


def test_every_panel_groups_and_filters_by_labels_that_its_metric_has() -> None:
    direct = re.compile(r"\bby \(([^)]*)\) \((?:increase\()?(lawc_\w+)(?:\{([^}]*)\})?[)\[]")
    checked = set()
    for query in _dashboard_queries():
        names = set(METRIC.findall(query))
        if not names or not names <= set(METRICS):
            continue
        for kept, name, filters in direct.findall(query):
            used = _labels(kept) | set(re.findall(r"(\w+)[=!]", filters))
            assert used <= set(METRICS[name][1]), query
            checked.add(name)
        # A joined query groups the whole by labels of either side.
        known = {label for name in names for label in METRICS[name][1]}
        for kept in re.findall(r"\b(?:by|on|group_left)\s*\(([^)]*)\)", query):
            assert _labels(kept) <= known | {""}, query
    assert len(checked) > 12


def test_the_table_of_what_needs_a_look_has_words_for_every_state_and_cause() -> None:
    table = _panel("What needs a look")
    extra = {"late", "fine", "no figures"}
    assert set(_shown(table, "state")) == {*STATES.values(), "none"} | extra
    advice = _shown(table, "why, and what to do")
    assert set(advice) == set(CAUSES) | extra
    # Grafana cuts a longer one off, and what to do comes last.
    assert max(map(len, advice.values())) <= 103


def test_the_graph_of_runs_names_every_result() -> None:
    [renamed] = [
        t["options"]["renameByName"]
        for t in _panel("Runs per day, by result")["transformations"]
        if t["id"] == "organize"
    ]
    assert set(renamed) == {"day\\result", *RESULTS}


def test_no_panel_counts_over_a_counter() -> None:
    """A run a day gives a counter that starts at 1 in every new worker: `increase` sees 0.
    The page of the machine can: its counters are there from the start, at 0."""
    for file in (EVERY, ONE):
        for panel in _panels(file):
            assert "_total" not in str(panel.get("targets")), panel["title"]


def test_every_line_is_three_thick() -> None:
    """A stack is of filled bands, so it has no lines."""
    graphs = [p for f in (EVERY, MACHINE) for p in _panels(f) if p["type"] == "timeseries"]
    assert graphs
    for graph in graphs:
        custom = graph["fieldConfig"]["defaults"]["custom"]
        stacked = custom.get("stacking", {}).get("mode") == "normal"
        assert custom["lineWidth"] == (0 if stacked else 3), graph["title"]


# --- W67: what each source is, on a page with every source and a page of its own -------- #


def test_a_late_daily_source_is_something_to_look_at() -> None:
    """By its daily runs: one by hand last night must not hide that this morning's is missing."""
    [target] = _panel("What needs a look")["targets"]
    late = re.search(
        r"\{([^}]*)\}\) unless on \(source\) \(time\(\) - (.+?) < 26 \* 3600\)", target["expr"]
    )
    assert late
    assert late[1] == 'source=~"$source", runs=~"daily.*", state=~"published|none"'
    assert late[2] == "max by (source) (lawc_source_last_daily_timestamp_seconds)"
    help_text = _panel("What needs a look")["description"]
    assert "26 hours" in help_text
    assert "36 hours" in help_text  # where the alert "source stale" fires
    [stale] = [rule for rule in _rules() if rule["title"] == "law-collector: source stale"]
    [threshold] = [d["model"] for d in stale["data"] if d["model"].get("type") == "threshold"]
    assert threshold["conditions"][0]["evaluator"]["params"] == [36]


def test_what_needs_a_look_is_never_empty() -> None:
    """Empty would read as good while the worker is down."""
    [target] = _panel("What needs a look")["targets"]
    fresh = "max(lawc_source_read_timestamp_seconds) > time() - 300"
    assert f"({fresh} unless on () " in target["expr"]
    assert f"absent({fresh})" in target["expr"]
    assert target["expr"].count('"no figures"') == 2


def _codes(panel: dict[str, Any], column: str) -> dict[int, str]:
    return {int(code): text for code, text in _shown(panel, column).items()}


def test_the_codes_of_a_run_have_the_same_meaning_in_the_code_and_on_the_page() -> None:
    runs = _panel("Its last 10 runs", ONE)
    [state] = _panel("State", ONE)["fieldConfig"]["defaults"]["mappings"]
    words = {name: said["text"] for name, said in state["options"].items()}
    results = {name: words[name] for name in STATES.values()} | {
        "stopped": "\N{EN DASH} stopped",
        "going on": "… going on",
    }
    assert set(results) == set(RESULT_CODES)
    assert _codes(runs, "result") == {
        **{RESULT_CODES[name]: text for name, text in results.items()},
        UNKNOWN: "? unknown",
    }
    kinds = {"scheduled": "daily", "manual": "by hand", "backfill": "backfill"}
    kinds["correction"] = "correction"
    assert _codes(runs, "kind") == {
        **{code: kinds[name] for name, code in KIND_CODES.items()},
        UNKNOWN: "unknown",
    }
    assert f"last {RECENT_RUNS} runs" in runs["title"]


def test_the_codes_of_a_day_have_the_same_signs_as_the_words() -> None:
    signs = _codes(_panel("Every source"), r"^\d\d$")
    words = _codes(_panel("Its last 10 runs", ONE), "result")
    del words[RESULT_CODES["going on"]]  # a run that goes on has no day yet
    expected = {0: "·"} | {code: text.split()[0] for code, text in words.items()}
    for code, sign in list(expected.items()):
        if code not in (0, RESULT_CODES["published"]):
            expected[PUBLISHED_BEFORE + code] = f"✓ {sign}"
    assert signs == expected


def test_a_page_takes_the_packed_number_of_a_run_apart() -> None:
    """`run_code` packs it, and its test takes it apart in the same way."""
    [target] = _panel("Its last 10 runs", ONE)["targets"]
    packed = 'max by (nth) (lawc_source_recent{source="$source", figure="run"})'
    for figure, unpacked in {
        "run": f"floor({packed} / 100)",
        "kind": f"floor({packed} / 10) % 10",
        "result": f"{packed} % 10",
    }.items():
        assert f'label_replace({unpacked}, "figure", "{figure}", "", "")' in target["expr"]


NAMED = re.compile(r'(?:in|[Tt]able|[Pp]anel|[Tt]ile|[Gg]raph) "([A-Z][^"]+)"')


def test_a_panel_that_a_message_names_exists() -> None:
    titles = {panel["title"] for file in (EVERY, ONE) for panel in _panels(file)}
    named = {name for _, _, text in _annotations() for name in NAMED.findall(text)}
    assert named == {"What needs a look"}
    assert named <= titles


@pytest.mark.parametrize("file", [EVERY, ONE])
def test_a_panel_that_a_help_text_names_is_on_that_page(file: str) -> None:
    titles = {panel["title"] for panel in _panels(file)}
    for panel in _panels(file):
        text = panel.get("description", "").replace(
            '"Being collected now" on the page with every source', ""
        )
        assert set(NAMED.findall(text)) <= titles, panel["title"]


def test_a_source_without_documents_is_not_one_that_was_not_counted() -> None:
    """0 against "not yet", in the index and on the page of the source alike."""
    not_counted = "(max(lawc_source_counted_timestamp_seconds) == bool 0)"
    [index] = [t for t in _panel("Every source")["targets"] if t["refId"] == "d"]
    assert not_counted in index["expr"]
    for title in ("Documents", "Texts"):
        tile = _panel(title, ONE)
        assert not_counted in tile["targets"][0]["expr"]
        [mapping] = tile["fieldConfig"]["defaults"]["mappings"]
        assert mapping["options"]["-1"]["text"] == "not yet"
    age = _panel("Age of these figures")
    assert any(
        "max(lawc_source_counted_timestamp_seconds) == 0" in t["expr"] for t in age["targets"]
    )


def _variable(file: str) -> dict[str, Any]:
    [found] = [v for v in _load(DASHBOARDS / file)["templating"]["list"] if v["name"] == "source"]
    return dict(found)


@pytest.mark.parametrize("file", [EVERY, ONE])
def test_a_source_is_picked_by_its_full_name(file: str) -> None:
    variable = _variable(file)
    assert variable["query"]["query"] == "query_result(max by (source, name) (lawc_source_info))"
    # The form of a line that Grafana makes of an answer: the labels in alphabetical order.
    line = '{name="Dutch laws and regulations", source="nl_bwb"} 1 1798556400000'
    pattern = variable["regex"].strip("/").replace("(?<", "(?P<")
    found = re.search(pattern, line)
    assert found
    assert found.groupdict() == {"text": "Dutch laws and regulations", "value": "nl_bwb"}


def test_a_name_opens_the_page_of_its_source_and_the_page_leads_back() -> None:
    page = _load(DASHBOARDS / ONE)
    for title in ("What needs a look", "Every source"):
        [links] = [
            prop["value"]
            for override in _panel(title)["fieldConfig"]["overrides"]
            if override["matcher"]["options"] == "source"
            for prop in override["properties"]
            if prop["id"] == "links"
        ]
        assert links[0]["url"] == f"/d/{page['uid']}?var-source=${{__data.fields.key}}"
    assert [link["url"] for link in page["links"]] == [f"/d/{_load(DASHBOARDS / EVERY)['uid']}"]


def test_the_page_with_every_source_never_shows_a_key_or_a_colour_per_source() -> None:
    """There will be hundreds: bars are per country, and tables use the full name."""
    keys = {"nl_bwb", "nl_op", "eu_cellar"}
    text = (DASHBOARDS / EVERY).read_text(encoding="utf-8")
    assert not [key for key in keys if key in text]
    bars = [p for p in _panels() if p["type"] == "barchart" and "lawc_source_day{" in str(p)]
    by_country = [p for p in bars if "sum by (day, country)" in p["targets"][0]["expr"]]
    assert len(by_country) == 3


def test_thousands_are_short_everywhere_but_in_the_last_hour() -> None:
    for file in (EVERY, ONE):
        for panel in _panels(file):
            if panel["type"] == "barchart" and "_usd" not in str(panel["targets"]):
                assert panel["fieldConfig"]["defaults"]["unit"] == "si: ", panel["title"]
    text = (DASHBOARDS / EVERY).read_text(encoding="utf-8")
    assert text.count('"locale"') == 1  # "in the last hour": 1,164 says more than 1.2 k


# --- the machine and the worker ---------------------------------------------------------- #


def _machine_queries() -> list[str]:
    return [str(t["expr"]) for panel in _panels(MACHINE) for t in panel.get("targets", [])]


def test_every_figure_of_the_machine_is_documented_and_read_by_a_panel() -> None:
    assert set(READ_OF_THE_MACHINE) <= _documented()
    read = {name for query in _machine_queries() for name in METRIC.findall(query)}
    traffic = {"lawc_http_requests_total", "lawc_http_request_duration_seconds_bucket"}
    assert read == set(READ_OF_THE_MACHINE) | traffic


def test_the_machine_page_uses_only_labels_and_words_that_its_figures_have() -> None:
    words = {
        "state": {"running", "due", "later"},
        "result": {"committed", "rolled back", "finished", "failed", "cut short"},
        "figure": {"half", "longest"},
        "source": {"memory", "disk"},
    }
    for query in _machine_queries():
        for name, filters in re.findall(r"(lawc_(?:db|jobs|fetch)\w*)\{([^}]*)\}", query):
            for label, value in re.findall(r'(\w+)="([^"]*)"', filters):
                assert label in READ_OF_THE_MACHINE[name][1], query
                assert value in words[label], query
        for kept, name in re.findall(r"by \((\w+)\) \((lawc_\w+)", query):
            assert kept in READ_OF_THE_MACHINE[name][1], query


def test_the_machine_page_shows_this_machine_only() -> None:
    """The home server's Prometheus has every machine's figures under the same names."""
    exporters = re.compile(
        r"""(?<!["|])\b((?:node|container|machine|law_collector)_\w+)(\{[^}]*\})?"""
    )
    found = [match for query in _machine_queries() for match in exporters.findall(query)]
    assert len(found) > 20
    for name, filters in found:
        assert 'hostname="law-collector"' in filters, name


def test_each_container_belongs_to_one_part() -> None:
    """A run by hand has a name of its own, or the one that `docker compose run` makes up."""
    parts = {
        "law-collector-prod-worker-1": "worker",
        "law-collector-prod-postgres-1": "postgres",
        "law-collector-prod-worker-run-54873fb7ed89": "backfills and other runs",
        "law-collector-prod-migrate-1": "backfills and other runs",
        "law-collector-prod-garage-init-1": "backfills and other runs",
        "lawc-backfill-eu_cellar-cif": "backfills and other runs",
        "node_exporter": "monitoring",
    }
    queries = [query for query in _machine_queries() if '"monitoring"' in query]
    assert len(queries) == 2  # CPU and memory
    for query in queries:
        rules = re.findall(r'"part", "([^"]+)", "name", "([^"]+)"', query)
        for name, expected in parts.items():
            part = ""
            for replacement, pattern in rules:  # as Prometheus does: the whole name, in turn
                if match := re.fullmatch(pattern, name):
                    part = match.expand(replacement.replace("$", "\\"))
            assert part == expected, name


def test_no_request_and_no_api_look_different() -> None:
    """0 while the API is down would read as: nobody asked. The worker has them too, at 0."""
    queries = [query for query in _machine_queries() if "lawc_http_" in query]
    assert queries
    for query in queries:
        assert "vector" not in query
        assert query.count("lawc_http_") == query.count('{role="api", ')


def test_the_uptime_checks_are_not_requests() -> None:
    for query in _machine_queries():
        for filters in re.findall(r"lawc_http_\w+\{([^}]*)\}", query):
            assert 'surface!="check"' in filters or re.search(r'surface="(?!check)', filters)


def test_the_pages_lead_to_each_other() -> None:
    every, machine = _load(DASHBOARDS / EVERY), _load(DASHBOARDS / MACHINE)
    assert [link["url"] for link in machine["links"]] == [f"/d/{every['uid']}"]
    assert [link["url"] for link in every["links"]] == [f"/d/{machine['uid']}"]


# --- W69: the repair agent, from the tables --------------------------------------------- #


def test_every_figure_of_the_agent_is_documented_and_read() -> None:
    assert set(READ) <= _documented()
    read = {n for query in _dashboard_queries() for n in METRIC.findall(query)}
    read |= {n for rule in _rules() for query in _queries(rule) for n in METRIC.findall(query)}
    # For a person who asks why the figures are old; the panels say it in words.
    assert set(READ) - read == {"lawc_healer_read_timestamp_seconds"}


def test_the_agents_panels_group_and_filter_by_labels_and_figures_that_exist() -> None:
    code = (ROOT / "src" / "lawc" / "healer" / "metrics.py").read_text(encoding="utf-8")
    queries = [q for q in _dashboard_queries() if set(METRIC.findall(q)) & set(READ)]
    assert len(queries) == 14
    for query in queries:
        for name, label, value in re.findall(r'(lawc_healer_\w+)\{(\w+)="(\w+)"\}', query):
            assert label in READ[name][1], query
            assert f'"{value}"' in code, query
        for kept, name in re.findall(r"by \(([^)]*)\) \((lawc_healer_\w+)", query):
            assert _labels(kept) <= set(READ[name][1]), query


def test_the_page_has_words_for_every_state_and_outcome_of_the_agent() -> None:
    overrides = _panel("The agent now")["fieldConfig"]["overrides"]
    assert {o["matcher"]["options"] for o in overrides} == set(AGENT_STATES)
    table = _panel("Last 10 sessions (all of one: lawc agent show <session>)")
    said = _codes(table, "outcome")
    assert set(said) == set(OUTCOME_CODES.values())
    for outcome, code in OUTCOME_CODES.items():
        assert outcome in said[code]


def test_a_month_without_a_session_is_never_shown_as_0_dollars() -> None:
    panel = _panel("Spent this month")
    spent = 'max(lawc_healer_month_usd{figure="spent"})'
    assert panel["targets"][0]["expr"] == f"{spent} > 0 or ({spent} == 0) - 1"
    [mapping] = panel["fieldConfig"]["defaults"]["mappings"]
    assert mapping["options"]["-1"]["text"] == "none yet this month"
    for title in ("Spent this month", "The agent now"):
        assert "does not answer" in _panel(title)["fieldConfig"]["defaults"]["noValue"]


def test_the_amounts_in_words_are_those_of_the_settings() -> None:
    settings = Settings(_env_file=None)
    cap, one = settings.healer_monthly_cap_usd, settings.healer_session_cap_usd
    left = _panel(f"Left this month (cap ${cap:.0f})")
    assert f"less the ${one:.0f} that a working session holds" in left["description"]
    assert f"Below ${one:.0f} no session starts" in left["description"]
    defaults = _panel("Spent per month")["fieldConfig"]["defaults"]
    assert defaults["max"] == defaults["thresholds"]["steps"][1]["value"] == cap


def test_the_bars_keep_a_month_without_a_session_and_give_it_no_amount() -> None:
    panel = _panel("Spent per month")
    assert [target["expr"] for target in panel["targets"]] == [
        "max by (month) (lawc_healer_spent_usd)",
        "max by (month) (lawc_healer_sessions)",  # every month, so the axis has no gap
    ]
    merge, organize, _ = panel["transformations"]
    assert merge["id"] == "merge"
    assert organize["options"]["excludeByName"]["Value #B"]


def test_the_alert_at_half_of_the_cap_comes_once() -> None:
    """For three hours after the moment that the tables give, so neither a restart nor a gap
    starts it again; and three hours is shorter than any repeat."""
    (rule,) = [r for r in _rules() if r["uid"] == "lawc-healer-half-spent"]
    [query] = _queries(rule)
    assert query == (
        'max(max_over_time(lawc_healer_month_usd{figure="spent"}[3h])) and on () (time() - '
        "max(max_over_time(lawc_healer_half_spent_timestamp_seconds[3h])) < 10800)"
    )
    assert rule["notification_settings"]["repeat_interval"] == "1d"
    assert rule["notification_settings"]["group_by"] == ["grafana_folder", "alertname"]
    assert rule["noDataState"] == "OK"


def test_the_web_page_alert_names_every_place_where_a_run_keeps_its_address() -> None:
    [rule] = [r for r in _rules() if r["title"].endswith("web page in place of a document")]
    for place in ("error", "failed_documents", "look_back.failed_documents", "look_back.error"):
        assert place in rule["annotations"]["summary"]

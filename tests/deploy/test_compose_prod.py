"""deploy/compose.prod.yml keeps the promises of docs/operations.md (W18).

These read the file as YAML, before Compose fills in its variables. CI's docker-build job
also runs `docker compose -f deploy/compose.prod.yml config --quiet` with a dummy `.env`,
which checks the syntax and that every required variable is named.
"""

import re
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]  # pyyaml: in the dev group through zensical
from fastapi.testclient import TestClient

from lawc.config import (
    LOCAL_DATABASE_URL,
    LOCAL_S3_ACCESS_KEY_ID,
    LOCAL_S3_SECRET_ACCESS_KEY,
    LOCAL_WEBHOOK_SIGNING_KEY,
    PORTAL_KEYS,
    Settings,
)
from lawc.roles import serve_app
from lawc.webhooks.targets import parse_refused_hosts

REPO = Path(__file__).resolve().parents[2]
COMPOSE = REPO / "deploy" / "compose.prod.yml"
APP = ("api", "worker", "migrate")
LONG_RUNNING = ("postgres", "garage", "api", "worker")
ONE_SHOT = ("garage-init", "migrate")
HEALER_PROFILE = ("agent-egress-proxy", "agent-runner")
# Keys whose value is a secret: never written in the file, only ${...} from `.env`.
SECRET_KEY = re.compile(r"PASSWORD|SECRET|TOKEN|SIGNING_KEY|ACCESS_KEY")
# A whole value that is one Compose variable, with an optional default or error text.
VARIABLE = re.compile(r"^\$\{[A-Z0-9_]+(?::?[-?][^}]*)?\}$")
DURATION = re.compile(r"(\d+)(h|m|s)")


def _load(text: str) -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load(text)
    return loaded


@pytest.fixture(scope="module")
def compose() -> dict[str, Any]:
    return _load(COMPOSE.read_text(encoding="utf-8"))


def _services(compose: dict[str, Any]) -> dict[str, dict[str, Any]]:
    services: dict[str, dict[str, Any]] = compose["services"]
    return services


def _default(setting: str) -> Any:
    return Settings.model_fields[setting].default


def _seconds(duration: str) -> int:
    """A Compose duration (`1h5m`, `65m`, `30s`) in seconds."""
    assert DURATION.sub("", duration) == "", duration
    unit = {"h": 3600, "m": 60, "s": 1}
    return sum(int(n) * unit[u] for n, u in DURATION.findall(duration))


def test_the_expected_services_and_only_them(compose: dict[str, Any]) -> None:
    assert set(_services(compose)) == {*LONG_RUNNING, *ONE_SHOT, *HEALER_PROFILE}


@pytest.mark.parametrize("service", APP)
def test_the_app_runs_in_production_from_the_published_image(
    compose: dict[str, Any], service: str
) -> None:
    app = _services(compose)[service]
    assert app["environment"]["LAWC_ENV"] == "production"
    assert app["image"] == "ghcr.io/johnmathews/law-collector:${LAWC_IMAGE_TAG:-latest}"
    # Never `.env`: it holds Garage's and Postgres's own secrets, which the app does not need.
    assert app["env_file"] == [{"path": "lawc.env", "required": False}]


def test_the_api_gets_its_client_ip_header_from_lawc_env(compose: dict[str, Any]) -> None:
    # Production settings refuse to start without LAWC_WEB_CLIENT_IP_HEADER (#36), and the
    # operator's lawc.env is how it reaches the API: the file must be loaded, and the
    # `environment` block, which wins over it, must not set the header (even to empty).
    api = _services(compose)["api"]
    assert {"path": "lawc.env", "required": False} in api["env_file"]
    assert "LAWC_WEB_CLIENT_IP_HEADER" not in api["environment"]


@pytest.mark.parametrize("service", APP)
def test_the_healer_is_off(compose: dict[str, Any], service: str) -> None:
    assert _services(compose)[service]["environment"]["LAWC_HEALER_ENABLED"] == "false"


def test_no_service_gets_the_docker_daemon(compose: dict[str, Any]) -> None:
    # The worker needs the daemon only for repair sessions; the owner decides how it gets
    # it when switching the healer on (docs/operations.md).
    for name, service in _services(compose).items():
        mounts = [str(volume) for volume in service.get("volumes", [])]
        assert not [m for m in mounts if "docker.sock" in m or "/var/run/docker" in m], name
        assert "DOCKER_HOST" not in service.get("environment", {}), name
        assert not service.get("privileged", False), name
    assert "docker.sock" not in COMPOSE.read_text(encoding="utf-8")


def test_no_secret_value_is_written_in_the_file(compose: dict[str, Any]) -> None:
    for name, service in _services(compose).items():
        for key, value in service.get("environment", {}).items():
            if SECRET_KEY.search(key):
                assert VARIABLE.match(str(value)), f"{name}: {key} is written inline"
    # The database URL carries the password: it is built from variables, never written.
    url = _services(compose)["api"]["environment"]["LAWC_DATABASE_URL"]
    credentials = url.removeprefix("postgresql+psycopg://").split("@", 1)[0]
    assert re.fullmatch(r"\$\{POSTGRES_USER:\?[^}]*\}:\$\{POSTGRES_PASSWORD:\?[^}]*\}", credentials)
    text = COMPOSE.read_text(encoding="utf-8")
    local_only = [
        LOCAL_DATABASE_URL,
        LOCAL_S3_ACCESS_KEY_ID,
        LOCAL_S3_SECRET_ACCESS_KEY,
        LOCAL_WEBHOOK_SIGNING_KEY,
        "lawc-local-password",
        "lawc-local-admin-token",
    ]
    assert [value for value in local_only if value in text] == []


def test_ports_are_published_on_the_lan_address_only(compose: dict[str, Any]) -> None:
    # Traefik (the public hostname) reaches the API's app port, Prometheus the API's and
    # the worker's metrics ports, all on the VM's LAN address. Postgres and Garage publish
    # nothing.
    published: dict[str, dict[str, int]] = {}
    for name, service in _services(compose).items():
        for port in service.get("ports", []):
            assert isinstance(port, dict), f"{name}: write ports in the long form, with host_ip"
            assert str(port["host_ip"]).startswith("${LAWC_BIND_ADDRESS:?"), name
            published.setdefault(name, {})[port["name"]] = port["target"]
    assert published == {
        "api": {"http": _default("api_port"), "metrics": _default("api_metrics_port")},
        "worker": {"metrics": _default("metrics_port")},
    }
    assert (_default("api_port"), _default("api_metrics_port"), _default("metrics_port")) == (
        8000,
        9102,
        9100,
    )


def test_the_api_port_traefik_reaches_serves_no_metrics(compose: dict[str, Any]) -> None:
    # The app port is the public hostname's upstream, and Cloudflare Access lets everyone
    # through to the API. The API answers 404 at /metrics there in production (lawc.roles);
    # Prometheus reads the metrics port.
    api = _services(compose)["api"]
    assert api["environment"]["LAWC_ENV"] == "production"
    assert api["command"] == ["api"]
    settings = Settings(
        _env_file=None,
        env="production",
        database_url="postgresql+psycopg://lawc:unused@db.invalid:5432/lawc",
        s3_access_key_id="GKaaaaaaaaaaaaaaaaaaaaaaaa",
        s3_secret_access_key="unused",
        web_client_ip_header="CF-Connecting-IP",
    )
    client = TestClient(serve_app(settings))
    assert client.get("/healthz").status_code == 200
    assert client.get("/metrics").status_code == 404


def test_every_long_running_service_has_limits_a_grace_period_and_a_restart_policy(
    compose: dict[str, Any],
) -> None:
    services = _services(compose)
    for name in LONG_RUNNING:
        service = services[name]
        assert service["restart"] == "unless-stopped", name
        assert service["mem_limit"], name
        assert _seconds(service["stop_grace_period"]) >= 30, name
        assert service["healthcheck"]["test"], name
    for name in (*ONE_SHOT, *HEALER_PROFILE):
        assert services[name]["restart"] == "no", name


def test_the_workers_grace_period_covers_its_own_shutdown_and_no_more(
    compose: dict[str, Any],
) -> None:
    # On SIGTERM the worker waits LAWC_WORKER_SHUTDOWN_GRACE_SECONDS for its jobs, then
    # closes a run still going and queues it again, then exits. Docker must not kill it
    # before that (the run would count as a stall), and a deploy must not wait for a run
    # of up to an hour. A webhook attempt (10 s by default) fits in the worker's grace.
    grace = _seconds(_services(compose)["worker"]["stop_grace_period"])
    shutdown = _default("worker_shutdown_grace_seconds")
    assert shutdown + 20 <= grace <= 120
    assert _default("webhook_timeout_seconds") < shutdown


def test_healthchecks_use_what_their_images_have(compose: dict[str, Any]) -> None:
    # The app image is python:3.13-slim plus the venv: no curl, no wget.
    services = _services(compose)
    for name in ("api", "worker"):
        test = services[name]["healthcheck"]["test"]
        assert test[:3] == ["CMD", "python", "-c"], name
        assert "curl" not in str(test) and "wget" not in str(test), name
    assert services["garage"]["healthcheck"]["test"] == ["CMD", "/garage", "status"]
    assert "pg_isready" in services["postgres"]["healthcheck"]["test"][1]


def test_migrations_run_before_the_api_and_the_worker(compose: dict[str, Any]) -> None:
    services = _services(compose)
    migrate = services["migrate"]
    assert (migrate["entrypoint"], migrate["command"]) == (["alembic"], ["upgrade", "head"])
    for name in ("api", "worker"):
        depends = services[name]["depends_on"]
        assert depends["migrate"] == {"condition": "service_completed_successfully"}, name
        assert depends["garage-init"] == {"condition": "service_completed_successfully"}, name


def test_the_healer_images_live_only_in_the_healer_profile(compose: dict[str, Any]) -> None:
    services = _services(compose)
    assert services["agent-egress-proxy"]["image"] == _default("healer_proxy_image")
    assert services["agent-runner"]["image"] == _default("healer_runner_image")
    for name, service in services.items():
        image = str(service.get("image", ""))
        agent = "agent-runner" in image or "egress-proxy" in image
        assert agent == (name in HEALER_PROFILE), name
        if agent:
            assert service["profiles"] == ["healer"], name
            assert service["network_mode"] == "none", name
        else:
            assert "profiles" not in service, name


def test_webhooks_never_target_the_servers_own_hostname(compose: dict[str, Any]) -> None:
    for name in ("api", "worker"):
        refused = _services(compose)[name]["environment"]["LAWC_WEBHOOK_REFUSED_HOSTS"]
        assert refused.startswith("${LAWC_PUBLIC_HOSTNAME:?"), name


def _interpolate(value: str, variables: dict[str, str]) -> str:
    """Fill in `${NAME:?error}` and `${NAME:-default}` as Compose does from `.env`."""

    def fill(match: re.Match[str]) -> str:
        name, kind, fallback = match.group(1), match.group(2), match.group(3) or ""
        given = variables.get(name, "")
        if kind == ":?" and not given:
            raise KeyError(name)
        return given or (fallback if kind == ":-" else "")

    return re.sub(r"\$\{([A-Z0-9_]+)(:[-?])?([^}]*)\}", fill, value)


HOSTNAME = {"LAWC_PUBLIC_HOSTNAME": "laws.example.org"}


@pytest.mark.parametrize(
    ("variables", "names", "networks"),
    [
        # Only the required hostname: the value Compose builds ends in two empty entries.
        (HOSTNAME, {"laws.example.org"}, []),
        (
            {**HOSTNAME, "LAWC_HOME_PUBLIC_IP": "203.0.113.7"},
            {"laws.example.org"},
            ["203.0.113.7/32"],
        ),
        # Every other name the tunnel and Traefik serve, or the zone apex; a trailing comma
        # in .env is harmless.
        (
            {**HOSTNAME, "LAWC_EXTRA_REFUSED_HOSTS": "grafana.example.org, example.org,"},
            {"laws.example.org", "grafana.example.org", "example.org"},
            [],
        ),
        (
            {
                **HOSTNAME,
                "LAWC_HOME_PUBLIC_IP": "203.0.113.7",
                "LAWC_EXTRA_REFUSED_HOSTS": "example.org",
            },
            {"laws.example.org", "example.org"},
            ["203.0.113.7/32"],
        ),
    ],
)
def test_the_refused_hosts_compose_builds_parse_with_any_optional_part_empty(
    compose: dict[str, Any], variables: dict[str, str], names: set[str], networks: list[str]
) -> None:
    for name in ("api", "worker"):
        value = _interpolate(
            _services(compose)[name]["environment"]["LAWC_WEBHOOK_REFUSED_HOSTS"], variables
        )
        refused = parse_refused_hosts(
            Settings(_env_file=None, webhook_refused_hosts=value).webhook_refused_hosts
        )
        assert refused.names == frozenset(names), name
        assert [str(network) for network in refused.networks] == networks, name


def test_the_refused_hosts_need_the_public_hostname(compose: dict[str, Any]) -> None:
    value = _services(compose)["worker"]["environment"]["LAWC_WEBHOOK_REFUSED_HOSTS"]
    with pytest.raises(KeyError, match="LAWC_PUBLIC_HOSTNAME"):
        _interpolate(value, {"LAWC_EXTRA_REFUSED_HOSTS": "example.org"})


def test_the_volumes_are_named(compose: dict[str, Any]) -> None:
    assert set(compose["volumes"]) == {"pgdata", "garage-meta", "garage-data"}
    assert compose["name"] == "law-collector-prod"  # never the local stack's volumes


def test_a_file_breaking_a_promise_fails_these_checks() -> None:
    # The checks themselves: a copy with an inline password and a public port is caught.
    text = COMPOSE.read_text(encoding="utf-8")
    broken = _load(
        text.replace(
            "POSTGRES_PASSWORD: ${POSTGRES_PASSWORD:?set POSTGRES_PASSWORD in .env}",
            "POSTGRES_PASSWORD: hunter2",
        ).replace("host_ip: ${LAWC_BIND_ADDRESS:?", "host_ip: 0.0.0.0 # ${LAWC_BIND_ADDRESS:?")
    )
    with pytest.raises(AssertionError, match="POSTGRES_PASSWORD is written inline"):
        test_no_secret_value_is_written_in_the_file(broken)
    with pytest.raises(AssertionError):
        test_ports_are_published_on_the_lan_address_only(broken)


def test_only_the_worker_gets_the_portals_settings(compose: dict[str, Any]) -> None:
    # Only the worker and its one-off containers ask a portal.
    names = {"LAWC_FETCH_CONTACT", *(f"LAWC_{name.upper()}" for name in PORTAL_KEYS)}
    for service in APP:
        environment = _services(compose)[service]["environment"]
        given = {name: environment[name] for name in names & environment.keys()}
        # Optional: without them everything else works on.
        wanted = {name: f"${{{name}:-}}" for name in names} if service == "worker" else {}
        assert given == wanted, service


def test_only_the_worker_gets_the_daily_emails_settings(compose: dict[str, Any]) -> None:
    # The API answers the internet, so the mail key is not in its container (W89).
    names = {f"LAWC_{name.upper()}" for name in Settings.model_fields if name.startswith("digest_")}
    for service in APP:
        environment = _services(compose)[service]["environment"]
        given = {name for name in environment if name.startswith("LAWC_DIGEST_")}
        assert given == (names if service == "worker" else set()), service
    worker = _services(compose)["worker"]["environment"]
    # Optional: a deployment without them has no email, and still starts.
    assert {name: worker[name] for name in names} == {name: f"${{{name}:-}}" for name in names}
    shared = _services(compose)["api"]["environment"]
    assert shared.items() <= worker.items()

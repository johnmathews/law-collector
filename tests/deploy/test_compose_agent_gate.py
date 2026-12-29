"""deploy/compose.agent-gate.yml: the only file that gives a service access to Docker (ADR-0021).

It is a second file beside compose.prod.yml. That one alone must stay the stack with the repair
agent off. The last tests let Docker Compose itself put the two together; they skip without
Docker, unless `LAWC_REQUIRE_STACK=1`.
"""

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]  # pyyaml: in the dev group through zensical

from lawc.config import Settings

REPO = Path(__file__).resolve().parents[2]
PROD = REPO / "deploy" / "compose.prod.yml"
GATE = REPO / "deploy" / "compose.agent-gate.yml"
DOCKER_COMPOSE = ("docker", "compose")
LIMITS = ("monthly_cap_usd", "session_cap_usd", "session_timeout_seconds")


@pytest.fixture(scope="module")
def services() -> dict[str, dict[str, Any]]:
    loaded: dict[str, dict[str, Any]] = yaml.safe_load(GATE.read_text(encoding="utf-8"))["services"]
    return loaded


def test_only_the_gate_gets_docker(services: dict[str, dict[str, Any]]) -> None:
    assert set(services) == {"worker", "agent-gate"}
    # The worker gets the folder of the gate's socket, read-only, and nothing of Docker.
    assert set(services["worker"]) == {"environment", "volumes"}
    socket_folder, github_key = services["worker"]["volumes"]
    assert socket_folder == "agent-gate:/run/agent-gate:ro"
    assert github_key.endswith(":/run/github-app:ro")
    socket = Path(Settings.model_fields["healer_gate_socket"].default)
    assert str(socket.parent) == "/run/agent-gate"


def test_the_gate_is_closed_and_has_no_secret(services: dict[str, dict[str, Any]]) -> None:
    gate = services["agent-gate"]
    assert gate["image"] == "ghcr.io/johnmathews/law-collector:${LAWC_IMAGE_TAG:-latest}"
    assert (gate["entrypoint"], gate["command"]) == (["python", "-m", "lawc.healer.gate"], [])
    assert (gate["network_mode"], gate["read_only"]) == ("none", True)
    assert (gate["cap_drop"], gate["security_opt"]) == (["ALL"], ["no-new-privileges:true"])
    assert gate["user"] == "10002:10001"  # not the worker's user, but its group: for the socket
    assert not {"env_file", "ports", "networks", "secrets", "privileged"} & set(gate)
    assert set(gate["environment"]) == {
        "LAWC_HEALER_ENABLED",
        *(f"LAWC_HEALER_{name.upper()}" for name in LIMITS),
        "LAWC_HEALER_GATE_DIR",
        "LAWC_HEALER_API_KEY_FILE",
        "DOCKER_CONFIG",
    }
    # Docker's socket, one folder of the VM at the same path on both sides, and the volume.
    docker, folder, volume = gate["volumes"]
    assert docker["source"] == docker["target"] == "/var/run/docker.sock"
    assert folder["source"] == folder["target"] == gate["environment"]["LAWC_HEALER_GATE_DIR"]
    assert docker["bind"] == folder["bind"] == {"create_host_path": False}
    assert volume == "agent-gate:/run/agent-gate"
    assert (gate["mem_limit"], gate["restart"]) == ("128m", "unless-stopped")
    assert gate["healthcheck"]["test"][:3] == ["CMD", "python", "-c"]


def test_the_image_has_the_gates_user_and_folder() -> None:
    text = (REPO / "Dockerfile").read_text(encoding="utf-8")
    assert "--uid 10002 --gid lawc" in text
    assert "install -d -o lawc-gate -g lawc -m 0750 /run/agent-gate" in text
    assert "\nUSER lawc:lawc\n" in text  # everything else runs as the app's user


# --- as Docker Compose puts them together ------------------------------------------------ #


@pytest.fixture(scope="module")
def compose_available() -> None:
    try:
        subprocess.run([*DOCKER_COMPOSE, "version"], check=True, capture_output=True)  # noqa: S603
    except (OSError, subprocess.CalledProcessError):
        if os.environ.get("LAWC_REQUIRE_STACK") == "1":
            raise
        pytest.skip("Docker Compose is not available")


def merged(tmp_path: Path, *files: Path, **variables: str) -> dict[str, dict[str, Any]]:
    required = set(re.findall(r"\$\{([A-Z0-9_]+):\?", "".join(f.read_text() for f in files)))
    env = {**dict.fromkeys(required, "1"), "LAWC_BIND_ADDRESS": "127.0.0.1", **variables}
    (tmp_path / ".env").write_text("".join(f"{k}={v}\n" for k, v in env.items()))
    named = [part for file in files for part in ("-f", str(file))]
    out = subprocess.run(  # noqa: S603 - fixed arguments
        [*DOCKER_COMPOSE, "--env-file", str(tmp_path / ".env"), *named, "config", "--format=json"],
        check=True,
        capture_output=True,
        env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"]},
    ).stdout
    services: dict[str, dict[str, Any]] = json.loads(out)["services"]
    return services


@pytest.mark.usefixtures("compose_available")
def test_the_first_file_alone_is_the_stack_with_the_agent_off(tmp_path: Path) -> None:
    # Even with the switch still in `.env`, as when a deploy forgets the second file.
    alone = merged(tmp_path, PROD, LAWC_HEALER_ENABLED="true")
    assert "agent-gate" not in alone
    for name in ("worker", "api", "migrate"):
        assert alone[name]["environment"]["LAWC_HEALER_ENABLED"] == "false"
        assert not alone[name].get("volumes")
    assert "docker.sock" not in json.dumps(alone)


@pytest.mark.usefixtures("compose_available")
def test_the_two_files_together_add_the_gate_and_touch_only_the_worker(tmp_path: Path) -> None:
    alone, both = merged(tmp_path, PROD), merged(tmp_path, PROD, GATE)
    gate, worker, before = both.pop("agent-gate"), both.pop("worker"), alone.pop("worker")
    assert both == alone
    assert "docker.sock" not in json.dumps([both, worker])
    assert "agent-gate" not in worker["depends_on"]  # nothing waits for it
    # The worker keeps all it had.
    added = {k: v for k, v in worker["environment"].items() if before["environment"].get(k) != v}
    assert set(added) == {*(f"LAWC_HEALER_{n.upper()}" for n in LIMITS), "LAWC_HEALER_BUNDLE_DIR"}
    for key in set(before) - {"environment", "volumes"}:
        assert worker[key] == before[key]
    # Off until `.env` says so, and then on for both, with the same limits.
    for name in LIMITS:
        value = worker["environment"][f"LAWC_HEALER_{name.upper()}"]
        assert value == gate["environment"][f"LAWC_HEALER_{name.upper()}"]
        assert value == str(Settings.model_fields[f"healer_{name}"].default)
    for switch in ("", "true"):
        now = merged(tmp_path, PROD, GATE, **({"LAWC_HEALER_ENABLED": switch} if switch else {}))
        for name in ("worker", "agent-gate"):
            assert now[name]["environment"]["LAWC_HEALER_ENABLED"] == (switch or "false")

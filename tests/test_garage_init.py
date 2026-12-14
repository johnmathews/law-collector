"""Tests for deploy/garage/init.py, the one-shot job that prepares local Garage.

A fake admin API mirrors the Garage v2 responses observed against `dxflrs/garage:v2.6.0`:
409 `KeyAlreadyExists` and `BucketAlreadyExists`, 404 `NoSuchAccessKey` and `NoSuchBucket`,
and a 503 `/health` until a layout is applied.
"""

import importlib.util
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

INIT_PATH = Path(__file__).resolve().parents[1] / "deploy" / "garage" / "init.py"
TOKEN = "test-admin-token"
NODE_ID = "ec30865694702a278159e303d3824052b3237fdae3859b11e646ca0e06e69da7"
KEY_ID = "GK0123456789abcdef01234567"
SECRET = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"


def _load_init() -> ModuleType:
    spec = importlib.util.spec_from_file_location("garage_init", INIT_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


garage_init = _load_init()


class PlainText(str):
    """A response body the fake sends as text/plain rather than JSON."""


class FakeGarage:
    """In-memory state of a single-node Garage cluster, as the admin API shows it."""

    def __init__(self) -> None:
        self.layout_version = 0
        self.roles: list[dict[str, Any]] = []
        self.staged: list[dict[str, Any]] = []
        self.keys: dict[str, dict[str, Any]] = {}
        self.buckets: dict[str, dict[str, Any]] = {}
        self.writes: list[str] = []
        self.health_failures_left = 0

    def handle(self, method: str, path: str, query: dict[str, str], body: Any) -> tuple[int, Any]:
        if path == "/health":
            # The real endpoint answers in plain text, not JSON.
            if self.health_failures_left > 0 or self.layout_version == 0:
                self.health_failures_left = max(0, self.health_failures_left - 1)
                return 503, PlainText("Garage is not operational")
            return 200, PlainText("Garage is fully operational")
        if method == "POST":
            self.writes.append(path)
        match path:
            case "/v2/GetClusterStatus":
                return 200, {
                    "layoutVersion": self.layout_version,
                    "nodes": [{"id": NODE_ID, "isUp": True}],
                }
            case "/v2/GetClusterLayout":
                return 200, {
                    "version": self.layout_version,
                    "roles": self.roles,
                    "stagedRoleChanges": self.staged,
                }
            case "/v2/UpdateClusterLayout":
                self.staged = body["roles"]
                return 200, {"version": self.layout_version, "stagedRoleChanges": self.staged}
            case "/v2/ApplyClusterLayout":
                if body["version"] != self.layout_version + 1:
                    return 500, {"code": "InternalError", "message": "Invalid new layout version"}
                self.layout_version += 1
                self.roles, self.staged = self.staged, []
                return 200, {"layout": {"version": self.layout_version}}
            case "/v2/ImportKey":
                if body["accessKeyId"] in self.keys:
                    return 409, {"code": "KeyAlreadyExists"}
                self.keys[body["accessKeyId"]] = {
                    "accessKeyId": body["accessKeyId"],
                    "secretAccessKey": body["secretAccessKey"],
                    "name": body["name"],
                }
                return 200, {"accessKeyId": body["accessKeyId"]}
            case "/v2/GetKeyInfo":
                key = self.keys.get(query["id"])
                if key is None:
                    return 404, {"code": "NoSuchAccessKey"}
                shown = dict(key)
                if query.get("showSecretKey") != "true":
                    shown.pop("secretAccessKey")
                return 200, shown
            case "/v2/CreateBucket":
                alias = body["globalAlias"]
                if alias in self.buckets:
                    return 409, {"code": "BucketAlreadyExists"}
                self.buckets[alias] = {"id": f"bucket-{alias}", "keys": []}
                return 200, self.buckets[alias]
            case "/v2/GetBucketInfo":
                bucket = self.buckets.get(query["globalAlias"])
                return (200, bucket) if bucket else (404, {"code": "NoSuchBucket"})
            case "/v2/AllowBucketKey":
                for bucket in self.buckets.values():
                    if bucket["id"] == body["bucketId"]:
                        bucket["keys"] = [
                            {"accessKeyId": body["accessKeyId"], "permissions": body["permissions"]}
                        ]
                        return 200, bucket
                return 404, {"code": "NoSuchBucket"}
        return 404, {"code": "NotFound"}


@pytest.fixture
def fake() -> Iterator[tuple[FakeGarage, str]]:
    state = FakeGarage()

    class Handler(BaseHTTPRequestHandler):
        def _serve(self, method: str) -> None:
            parsed = urlparse(self.path)
            if parsed.path != "/health" and self.headers.get("Authorization") != f"Bearer {TOKEN}":
                self.send_response(403)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length)) if length else None
            query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
            status, payload = state.handle(method, parsed.path, query, body)
            if isinstance(payload, PlainText):
                data, content_type = payload.encode(), "text/plain"
            else:
                data, content_type = json.dumps(payload).encode(), "application/json"
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            self._serve("GET")

        def do_POST(self) -> None:
            self._serve("POST")

        def log_message(self, format: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state, f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def _config(url: str) -> Any:
    return garage_init.InitConfig(
        admin_url=url,
        admin_token=TOKEN,
        access_key_id=KEY_ID,
        secret_access_key=SECRET,
        bucket="lawc-raw",
        zone="dc1",
        capacity_bytes=1_000_000_000,
        key_name="lawc-local",
        attempts=20,
        delay_seconds=0.01,
    )


def test_first_run_lays_out_cluster_creates_key_and_bucket(fake: tuple[FakeGarage, str]) -> None:
    state, url = fake
    garage_init.run(_config(url))

    assert state.layout_version == 1
    assert state.roles == [{"id": NODE_ID, "zone": "dc1", "capacity": 1_000_000_000, "tags": []}]
    assert state.keys[KEY_ID]["secretAccessKey"] == SECRET
    bucket = state.buckets["lawc-raw"]
    assert bucket["keys"] == [
        {"accessKeyId": KEY_ID, "permissions": {"read": True, "write": True, "owner": True}}
    ]


def test_second_run_changes_nothing(fake: tuple[FakeGarage, str]) -> None:
    state, url = fake
    garage_init.run(_config(url))
    writes_after_first = list(state.writes)

    garage_init.run(_config(url))

    assert state.layout_version == 1
    assert state.writes == writes_after_first


def test_waits_for_health_after_layout(fake: tuple[FakeGarage, str]) -> None:
    state, url = fake
    state.health_failures_left = 3
    garage_init.run(_config(url))
    assert state.health_failures_left == 0


def test_existing_key_with_another_secret_is_an_error(fake: tuple[FakeGarage, str]) -> None:
    state, url = fake
    state.keys[KEY_ID] = {"accessKeyId": KEY_ID, "secretAccessKey": "other", "name": "x"}
    with pytest.raises(garage_init.InitError, match="different secret"):
        garage_init.run(_config(url))


def test_gives_up_when_garage_never_answers() -> None:
    config = _config("http://127.0.0.1:9")  # discard port: nothing listens
    with pytest.raises(garage_init.InitError, match="did not answer"):
        garage_init.run(config)


def test_config_from_environment_requires_the_secrets() -> None:
    with pytest.raises(garage_init.InitError, match="GARAGE_ADMIN_TOKEN"):
        garage_init.InitConfig.from_env({})

    config = garage_init.InitConfig.from_env(
        {
            "GARAGE_ADMIN_URL": "http://garage:3903",
            "GARAGE_ADMIN_TOKEN": TOKEN,
            "LAWC_S3_ACCESS_KEY_ID": KEY_ID,
            "LAWC_S3_SECRET_ACCESS_KEY": SECRET,
            "LAWC_S3_BUCKET": "lawc-raw",
        }
    )
    assert config.admin_url == "http://garage:3903"
    assert config.capacity_bytes == 10 * 1024**3
    assert config.zone == "dc1"

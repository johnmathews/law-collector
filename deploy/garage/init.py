"""Prepare a single-node Garage for law-collector, idempotently.

Run by the one-shot `garage-init` Compose service after `garage` is up. Garage's image has
no shell, so this talks to Garage's admin API (v2) over HTTP instead of scripting its CLI.
Standard library only. Each step checks first and changes nothing when already done:

1. assign the node a role (zone, capacity) and apply layout version 1
2. wait until `/health` answers 200 (the cluster can serve requests)
3. import the access key from the environment (fixed local credentials, so the app knows it)
4. create the bucket
5. allow the key to read, write and own the bucket

Environment: GARAGE_ADMIN_URL, GARAGE_ADMIN_TOKEN, LAWC_S3_ACCESS_KEY_ID,
LAWC_S3_SECRET_ACCESS_KEY, LAWC_S3_BUCKET; optional GARAGE_ZONE, GARAGE_CAPACITY_BYTES.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass
from email.message import Message
from typing import Any, Self


class InitError(Exception):
    """Garage could not be prepared; the message says what to do."""


@dataclass(frozen=True)
class InitConfig:
    admin_url: str
    admin_token: str
    access_key_id: str
    secret_access_key: str
    bucket: str
    zone: str = "dc1"
    capacity_bytes: int = 10 * 1024**3
    key_name: str = "lawc-local"
    attempts: int = 60
    delay_seconds: float = 1.0

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> Self:
        required = (
            "GARAGE_ADMIN_TOKEN",
            "LAWC_S3_ACCESS_KEY_ID",
            "LAWC_S3_SECRET_ACCESS_KEY",
            "LAWC_S3_BUCKET",
        )
        missing = [name for name in required if not env.get(name)]
        if missing:
            msg = f"missing environment variables: {', '.join(missing)} (see .env.example)"
            raise InitError(msg)
        return cls(
            admin_url=env.get("GARAGE_ADMIN_URL", "http://garage:3903"),
            admin_token=env["GARAGE_ADMIN_TOKEN"],
            access_key_id=env["LAWC_S3_ACCESS_KEY_ID"],
            secret_access_key=env["LAWC_S3_SECRET_ACCESS_KEY"],
            bucket=env["LAWC_S3_BUCKET"],
            zone=env.get("GARAGE_ZONE", "dc1"),
            capacity_bytes=int(env.get("GARAGE_CAPACITY_BYTES", str(10 * 1024**3))),
        )


class AdminApi:
    """A minimal client for Garage's admin API v2."""

    def __init__(self, config: InitConfig) -> None:
        self._base = config.admin_url.rstrip("/")
        self._token = config.admin_token

    def call(
        self,
        method: str,
        endpoint: str,
        body: Mapping[str, Any] | None = None,
        query: Mapping[str, str] | None = None,
    ) -> tuple[int, Any]:
        url = f"{self._base}{endpoint}"
        if query:
            url = f"{url}?{urllib.parse.urlencode(query)}"
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(url, data=data, method=method)  # noqa: S310
        request.add_header("Authorization", f"Bearer {self._token}")
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
                return response.status, _body(response.headers, response.read())
        except urllib.error.HTTPError as error:
            return error.code, _body(error.headers, error.read())

    def expect(
        self,
        method: str,
        endpoint: str,
        body: Mapping[str, Any] | None = None,
        query: Mapping[str, str] | None = None,
    ) -> Any:
        status, payload = self.call(method, endpoint, body, query)
        if status != 200:
            msg = f"{method} {endpoint} returned {status}: {payload}"
            raise InitError(msg)
        return payload


def _body(headers: Message, raw: bytes) -> Any:
    """Decode JSON responses; keep anything else (such as `/health`'s text) as text."""
    if not raw:
        return None
    if headers.get_content_type() == "application/json":
        return json.loads(raw)
    return raw.decode(errors="replace")


def _log(message: str) -> None:
    print(json.dumps({"logger": "garage-init", "msg": message}), flush=True)


def wait_until_answering(api: AdminApi, config: InitConfig) -> dict[str, Any]:
    """Return the cluster status once the admin API answers."""
    for _ in range(config.attempts):
        try:
            status, payload = api.call("GET", "/v2/GetClusterStatus")
        except OSError:
            status, payload = 0, None
        if status == 200 and isinstance(payload, dict):
            return payload
        time.sleep(config.delay_seconds)
    msg = f"Garage admin API at {config.admin_url} did not answer; is the garage service up?"
    raise InitError(msg)


def ensure_layout(api: AdminApi, config: InitConfig, status: Mapping[str, Any]) -> None:
    if status["layoutVersion"] > 0:
        _log(f"layout already applied (version {status['layoutVersion']})")
        return
    node_id = status["nodes"][0]["id"]
    role = {"id": node_id, "zone": config.zone, "capacity": config.capacity_bytes, "tags": []}
    api.expect("POST", "/v2/UpdateClusterLayout", {"roles": [role]})
    api.expect("POST", "/v2/ApplyClusterLayout", {"version": 1})
    _log(f"layout version 1 applied to node {node_id[:16]}")


def wait_until_healthy(api: AdminApi, config: InitConfig) -> None:
    for _ in range(config.attempts):
        try:
            status, _ = api.call("GET", "/health")
        except OSError:
            status = 0
        if status == 200:
            return
        time.sleep(config.delay_seconds)
    msg = "Garage did not report healthy after the layout was applied"
    raise InitError(msg)


def ensure_key(api: AdminApi, config: InitConfig) -> None:
    status, payload = api.call(
        "GET", "/v2/GetKeyInfo", query={"id": config.access_key_id, "showSecretKey": "true"}
    )
    if status == 200:
        if payload.get("secretAccessKey") != config.secret_access_key:
            msg = (
                f"key {config.access_key_id} exists in Garage with a different secret. "
                "Garage never re-imports a key id: put the original secret back in .env, "
                "or choose a new LAWC_S3_ACCESS_KEY_ID."
            )
            raise InitError(msg)
        _log(f"key {config.access_key_id} already present")
        return
    if status != 404:
        msg = f"GET /v2/GetKeyInfo returned {status}: {payload}"
        raise InitError(msg)
    api.expect(
        "POST",
        "/v2/ImportKey",
        {
            "accessKeyId": config.access_key_id,
            "secretAccessKey": config.secret_access_key,
            "name": config.key_name,
        },
    )
    _log(f"key {config.access_key_id} imported")


def ensure_bucket(api: AdminApi, config: InitConfig) -> dict[str, Any]:
    status, payload = api.call("GET", "/v2/GetBucketInfo", query={"globalAlias": config.bucket})
    if status == 200:
        _log(f"bucket {config.bucket} already present")
        return dict(payload)
    if status != 404:
        msg = f"GET /v2/GetBucketInfo returned {status}: {payload}"
        raise InitError(msg)
    created = api.expect("POST", "/v2/CreateBucket", {"globalAlias": config.bucket})
    _log(f"bucket {config.bucket} created")
    return dict(created)


def ensure_access(api: AdminApi, config: InitConfig, bucket: Mapping[str, Any]) -> None:
    wanted = {"read": True, "write": True, "owner": True}
    for grant in bucket.get("keys", []):
        if grant.get("accessKeyId") == config.access_key_id and all(
            grant.get("permissions", {}).get(name) for name in wanted
        ):
            _log(f"key already has read, write and owner on {config.bucket}")
            return
    api.expect(
        "POST",
        "/v2/AllowBucketKey",
        {"bucketId": bucket["id"], "accessKeyId": config.access_key_id, "permissions": wanted},
    )
    _log(f"key granted read, write and owner on {config.bucket}")


def run(config: InitConfig) -> None:
    api = AdminApi(config)
    status = wait_until_answering(api, config)
    ensure_layout(api, config, status)
    wait_until_healthy(api, config)
    ensure_key(api, config)
    bucket = ensure_bucket(api, config)
    ensure_access(api, config, bucket)
    _log("garage ready")


def main() -> int:
    try:
        run(InitConfig.from_env(os.environ))
    except InitError as error:
        print(json.dumps({"logger": "garage-init", "error": str(error)}), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

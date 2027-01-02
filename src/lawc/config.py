"""Typed settings, read from `LAWC_*` environment variables and a local `.env` file.

Defaults point at the local Compose stack as seen from the host (`make up`), so tests and
host-side commands work after `cp .env.example .env`. Inside Compose, `docker-compose.yml`
overrides the host names (`postgres`, `garage`).
LAWC_ENV itself defaults to `production`, which refuses those local credentials, so the
local stack's `.env` sets `LAWC_ENV=local` and a deployment that forgets it cannot start.
"""

import re
from decimal import Decimal
from functools import lru_cache
from typing import Final, Literal, Self

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
Environment = Literal["local", "test", "production"]

# Local-only values, public on purpose (they are also in `.env.example`). A production
# process refuses to start with any of them, so a missing variable cannot fall back to them.
LOCAL_DATABASE_URL = "postgresql+psycopg://lawc:lawc-local-password@localhost:15432/lawc"
LOCAL_S3_ACCESS_KEY_ID = "GK0123456789abcdef01234567"
LOCAL_S3_SECRET_ACCESS_KEY = "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"  # noqa: S105
# The local stack's webhook signing key (an ed25519 private key, Standard Webhooks
# `whsk_` form). Public, so anything signed with it proves nothing: only a process with
# LAWC_ENV=local set explicitly signs with it (`lawc.webhooks.signing.signing_key_refusal`).
LOCAL_WEBHOOK_SIGNING_KEY = "whsk_xuVdLwDaAGNh9HOM53tDkGhlnN6Je857b1qQ4kw7bb4="
# The settings that a `source.toml` may name as a host's `bearer_setting`: each holds the key of
# one portal. No other secret is among them, so no source can send one to a portal. The hosts
# that may get the key are here and not only in `source.toml`, which a repair can change. A key
# without a host goes nowhere.
PORTAL_KEYS: Final[dict[str, frozenset[str]]] = {
    "uk_fca_handbook_api_key": frozenset({"api.handbook.fca.org.uk"}),
}
_WEBHOOK_KEY_PATTERN = re.compile(r"^whsk_[A-Za-z0-9+/]{43}=$")
# An origin as a browser sends it: scheme, host and an optional port, nothing else.
_ORIGIN_PATTERN = re.compile(r"^https?://[a-z0-9.-]+(:[0-9]{1,5})?$")


def _split(value: str) -> list[str]:
    """The non-empty entries of a comma-separated setting."""
    return [entry.strip() for entry in value.split(",") if entry.strip()]


class GateSettings(BaseSettings):
    """What the agent gate reads (`python -m lawc.healer.gate`, ADR-0021): the repair agent's
    switch, caps and containers. No password and no key is among them, so the gate has none to
    lose. The worker reads the same ones, through `Settings`."""

    model_config = SettingsConfigDict(
        env_prefix="LAWC_",
        env_file=".env",
        env_file_encoding="utf-8",
        # `.env` also holds Compose-only keys (POSTGRES_*, GARAGE_*): skip them.
        extra="ignore",
        # An error names the setting and the rule. What was given can be a secret.
        hide_input_in_errors=True,
    )

    log_level: LogLevel = "INFO"

    # Off until the owner switches it on: the worker then asks for no session, and the gate
    # starts none. Caps in US dollars; a session reserves its whole cap before it starts.
    # The API key belongs to the egress proxy alone: `healer_api_key_file` is the path, on
    # the Docker host, of the file the home server's secret store deploys; nothing here
    # reads it.
    healer_enabled: bool = False
    healer_monthly_cap_usd: Decimal = Field(
        default=Decimal(50), gt=0, max_digits=12, decimal_places=6
    )
    healer_session_cap_usd: Decimal = Field(
        default=Decimal(5), gt=0, max_digits=12, decimal_places=6
    )
    healer_model: str = Field(default="claude-opus-5-5", min_length=1)
    healer_runner_image: str = Field(
        default="ghcr.io/johnmathews/law-collector-agent-runner:latest", min_length=1
    )
    healer_proxy_image: str = Field(
        default="ghcr.io/johnmathews/law-collector-egress-proxy:latest", min_length=1
    )
    healer_api_key_file: str = ""
    healer_egress_network: str = Field(default="bridge", min_length=1)
    healer_session_timeout_seconds: int = Field(default=1800, ge=60)
    # Where the worker reaches the agent gate, and the gate's own folder, at the same path in
    # its container and on the Docker host: the files of a session, and its count of the money.
    healer_gate_socket: str = Field(default="/run/agent-gate/gate.sock", min_length=1)
    healer_gate_dir: str = ""

    @model_validator(mode="after")
    def _session_cap_within_monthly_cap(self) -> Self:
        if self.healer_session_cap_usd > self.healer_monthly_cap_usd:
            msg = (
                "LAWC_HEALER_SESSION_CAP_USD must not exceed LAWC_HEALER_MONTHLY_CAP_USD "
                f"({self.healer_session_cap_usd} > {self.healer_monthly_cap_usd})"
            )
            raise ValueError(msg)
        return self


class Settings(GateSettings):
    """Every runtime setting the service reads. One instance per process (`get_settings`)."""

    # The default is production (W18), so a deployment that forgets LAWC_ENV still
    # refuses the local-only credentials below (`_production_needs_real_credentials`).
    # The local stack declares `LAWC_ENV=local` in `.env` (from `.env.example`); the tests
    # run with `LAWC_ENV=test` (tests/conftest.py). Anything that opens a demo credential
    # needs `LAWC_ENV=local` set explicitly (`demo_credentials_allowed`).
    env: Environment = "production"

    # Postgres, through SQLAlchemy on psycopg 3. Hidden from repr: it holds a password.
    database_url: str = Field(
        default=LOCAL_DATABASE_URL,
        repr=False,
    )

    # Garage, through its S3 API.
    s3_endpoint_url: str = "http://localhost:3900"
    s3_region: str = "garage"
    s3_bucket: str = "lawc-raw"
    s3_access_key_id: str = LOCAL_S3_ACCESS_KEY_ID
    s3_secret_access_key: SecretStr = SecretStr(LOCAL_S3_SECRET_ACCESS_KEY)

    # Processes. The API serves /metrics on its own port; the worker on `metrics_port`.
    api_host: str = "0.0.0.0"  # noqa: S104  (listens on all interfaces inside its container)
    api_port: int = Field(default=8000, ge=0, le=65535)
    metrics_port: int = Field(default=9100, ge=0, le=65535)
    # The API's /metrics, on a port of their own (W18): the app port is the public one,
    # so it answers 404 there outside the local stack (lawc.roles, docs/operations.md).
    api_metrics_port: int = Field(default=9102, ge=0, le=65535)
    worker_interval_seconds: float = Field(default=30.0, gt=0)
    # The worker's housekeeping (W18): docs/collectors.md §7. A `doing` job whose worker
    # has sent no heartbeat for this long (procrastinate beats every 10 s) is retried
    # once, then failed, so its run lock is released. Staged items of finished runs older
    # than the retention (3 days, the owner's choice on 2026-12-21; docs/operations.md
    # §10.5) are deleted, except a held or quarantined run's and each source's latest
    # published run's.
    worker_stalled_after_seconds: int = Field(default=300, ge=60)
    worker_staged_item_retention_days: int = Field(default=3, ge=1)
    # On SIGTERM the worker waits this long for the jobs in hand, then cuts them short: a
    # run is closed `cancelled` and queued again as a new job, which is not a stall.
    # Compose's stop_grace_period stays above it (deploy/compose.prod.yml).
    worker_shutdown_grace_seconds: int = Field(default=30, ge=1, le=600)

    # The portals (docs/fetch-layer.md §2.2 and §2.3). Nothing here checks the contact or a key:
    # a wrong one costs the contact or that portal's source, never the worker or the API.
    fetch_contact: str = ""
    uk_fca_handbook_api_key: SecretStr = SecretStr("")

    # Health checks (W10): what makes a run quarantined. docs/health.md §4 and §5 explain each.
    health_baseline_days: int = Field(default=28, ge=1)
    health_baseline_min_runs: int = Field(default=3, ge=1)
    health_volume_z: float = Field(default=3.5, gt=0)
    # A run must list again what earlier runs listed in the hours it reads twice (W77).
    health_known_again_due_min: int = Field(default=20, ge=1)
    health_known_again_ratio_min: float = Field(default=0.8, gt=0, le=1)
    health_start_days_max: int = Field(default=7, ge=1)
    health_null_rate_max: float = Field(default=0.2, ge=0, lt=1)
    health_parse_failure_rate_max: float = Field(default=0.05, ge=0, lt=1)
    health_fetch_failure_rate_max: float = Field(default=0.2, ge=0, lt=1)
    # W34: the highest share of fetched documents that may be `unverified` (the source's
    # declared size and hash both disagree with the file it serves: a stale record) before
    # the run is held for review, never quarantined. Daily runs, then backfills.
    health_unverified_rate_max: float = Field(default=0.05, ge=0, le=1)
    health_unverified_rate_max_backfill: float = Field(default=0.05, ge=0, le=1)

    # The API (W13): docs/api.md §3 and §4. A key without a quota of its own may make this
    # many counted requests per UTC day. The contact is named in every 401's "how to get a
    # key" sentence; a deployment sets it to a real address.
    api_default_daily_quota: int = Field(default=1000, ge=1)
    api_access_contact: str = Field(default="the person who invited you to the beta", min_length=1)

    # The standard local demo login (see CLAUDE.md). `lawc keys demo` seeds the demo API
    # key (docs/api.md §9), `lawc accounts demo` the demo account that signs in to the web
    # app (docs/web-app.md §7); every seed, and the API before it accepts the demo key or
    # the demo sign-in, checks `demo_credentials_allowed` first.
    demo_email: str = "demo@example.com"
    demo_password: SecretStr = SecretStr("demo-password")
    demo_username: str = "demo"

    # The subscriber web app at /app (W17): docs/web-app.md. A session ends at its absolute
    # lifetime however active it is, or sooner after `web_session_idle_hours` without a
    # request. The session cookie is Secure unless `web_cookie_secure` is off, which only
    # the local stack's plain http needs; production refuses it. Allowed origins:
    # comma-separated `scheme://host[:port]` that may make unsafe calls to /app/api besides
    # the API's own (a dev server, say); empty: only its own; production refuses http ones.
    # The client IP header names the header a trusted proxy puts the caller's address in;
    # empty: the connection's own address. Set it only where every request comes through
    # that proxy, since anyone can send the header: production behind the Cloudflare tunnel
    # sets `CF-Connecting-IP` (docs/operations.md §8). Production refuses it empty, since
    # sign-in throttling would then count every caller as the proxy's one address.
    web_session_max_age_hours: int = Field(default=336, ge=1, le=8784)
    web_session_idle_hours: int = Field(default=24, ge=1)
    web_cookie_secure: bool = True
    web_allowed_origins: str = ""
    web_client_ip_header: str = ""

    # Accounts (W17): docs/web-app.md §6. Sign-in is refused, before the password is
    # checked, once in the window there are `account_login_max_failures` failed attempts
    # for one email from one client (since that pair's last success), or
    # `account_login_email_max_failures` for the email from anywhere (since its last
    # success), or `account_login_ip_max_failures` from the client. At most
    # `account_password_hash_concurrency` password hashes run at once per process. An
    # account may hold `account_max_keys` keys that are not revoked.
    account_login_max_failures: int = Field(default=5, ge=1)
    account_login_email_max_failures: int = Field(default=50, ge=1)
    account_login_ip_max_failures: int = Field(default=20, ge=1)
    account_password_hash_concurrency: int = Field(default=2, ge=1, le=64)
    account_login_window_seconds: int = Field(default=900, ge=60)
    account_max_keys: int = Field(default=10, ge=1, le=100)

    # The repair agent (W11): docs/repair-agent.md §8. The switch, the caps and what the agent
    # gate needs are in `GateSettings`.
    healer_max_turns: int = Field(default=60, ge=1)
    # How long the texts of a session stay: its steps, patch and replay (W69, the owner's
    # choice on 2026-12-29). Its outcome, times, tokens and cost stay for good.
    healer_text_days: int = Field(default=90, ge=1)

    # Incidents and pull requests (W12): docs/repair-agent.md §9 and §10. Bundles are
    # written under `healer_bundle_dir`, a folder of the worker's own.
    # The GitHub App opens the agent's pull requests; it is unset until the owner creates
    # it (all three of id, installation and key file, or none). Its private key is only
    # ever a file path: `openssl` signs with the file, and nothing here reads it.
    healer_bundle_dir: str = ""
    healer_github_app_id: str = ""
    healer_github_installation_id: str = ""
    healer_github_app_private_key_file: str = ""
    healer_github_repository: str = Field(
        default="johnmathews/law-collector", pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"
    )
    healer_github_base_branch: str = Field(default="main", min_length=1)
    healer_github_api_url: str = Field(default="https://api.github.com", pattern=r"^https://")
    # Triage's automatic runs (W12): docs/repair-agent.md §9.1. A quarantined run's retry
    # or fallback-route run waits `healer_retry_delay_seconds`, doubled for each earlier
    # quarantined run of the source in the window. Once the source has more than
    # `healer_retry_limit` quarantined runs in `healer_retry_window_seconds` (counted since
    # its last publishable run), no automatic run is queued; 0 turns them off.
    healer_retry_limit: int = Field(default=3, ge=0)
    healer_retry_window_seconds: int = Field(default=21600, ge=60)
    healer_retry_delay_seconds: int = Field(default=300, ge=0)
    # Agent sessions per incident (W12): docs/repair-agent.md §9.1. Once an incident has had
    # this many, no heal job is queued for it and the driver starts no further session; it
    # stays `unhealed`, so its alert stays on, until the owner fixes the source.
    healer_max_attempts_per_incident: int = Field(default=2, ge=1)

    # Webhooks (W15): docs/webhooks.md. The ed25519 key that signs every delivery, as
    # `whsk_` plus the base64 of its 32-byte seed (`python -m lawc.webhooks keygen` makes
    # one). The default is the public local key, which a process signs with only when
    # LAWC_ENV=local is set explicitly. Timeout: all of one attempt (resolving the name,
    # connecting, TLS, the answer), so a slot is never held longer (§4). Private targets
    # are for local demos and need LAWC_ENV=local set explicitly. Concurrency: delivery
    # jobs the worker runs at once, beside the runs queue's one and the dispatcher's one.
    webhook_signing_key: SecretStr = SecretStr(LOCAL_WEBHOOK_SIGNING_KEY)
    webhook_timeout_seconds: float = Field(default=10.0, gt=0, le=30)
    webhook_allow_private_targets: bool = False
    webhook_concurrency: int = Field(default=4, ge=1, le=50)
    # The deployment's own hosts (W18, docs/webhooks.md §6): its public hostname and the
    # home's public address pass the public-address check, but a webhook to them would
    # loop back through the tunnel (hairpin NAT). Comma-separated host names (each also
    # covers the names under it) and IP addresses or CIDR networks; empty: none.
    webhook_refused_hosts: str = ""

    # The daily email to the owner (W89): docs/daily-email.md. Off while the key, the sender or
    # the recipient is empty. An incomplete set is a warning in the worker's log and never an
    # error: a worker that does not start collects nothing. Without Grafana's address the email
    # says that alerts are missing.
    digest_resend_api_key: SecretStr = SecretStr("")
    digest_from: str = ""
    digest_to: str = ""
    digest_grafana_url: str = ""

    # What each document is about (docs/specs/270102-law-topics.md). Off while the key or the
    # sources are empty. The title and the opening text of these sources' documents go to
    # TypeSafe AI, which answers with probabilities. The cap is for new and
    # changed documents in a month; at 0 nothing is asked.
    topics_jev_api_key: SecretStr = SecretStr("")
    topics_sources: str = ""
    topics_month_cap_dollars: float = Field(default=5.0, ge=0, le=1000)

    @field_validator("database_url")
    @classmethod
    def _must_be_postgres(cls, value: str) -> str:
        if not value.startswith(("postgresql://", "postgresql+psycopg://")):
            msg = "LAWC_DATABASE_URL must start with postgresql+psycopg:// (or postgresql://)"
            raise ValueError(msg)
        return value

    @field_validator("webhook_signing_key")
    @classmethod
    def _must_be_a_signing_key(cls, value: SecretStr) -> SecretStr:
        # The key itself never goes into the message.
        if not _WEBHOOK_KEY_PATTERN.match(value.get_secret_value()):
            msg = (
                "LAWC_WEBHOOK_SIGNING_KEY must be an ed25519 key as whsk_ plus 44 characters of "
                "base64 (python -m lawc.webhooks keygen makes one)"
            )
            raise ValueError(msg)
        return value

    @field_validator("webhook_refused_hosts")
    @classmethod
    def _must_be_hosts(cls, value: str) -> str:
        # Imported here: lawc.webhooks.targets reads these settings.
        from lawc.webhooks.targets import parse_refused_hosts

        parse_refused_hosts(value)  # a ValueError names the entry
        return value

    @field_validator("web_allowed_origins")
    @classmethod
    def _must_be_origins(cls, value: str) -> str:
        for entry in _split(value):
            if not _ORIGIN_PATTERN.match(entry.lower()):
                msg = (
                    f"LAWC_WEB_ALLOWED_ORIGINS: {entry!r} is not an origin; give scheme and host "
                    "only, such as https://app.example.com or http://localhost:5173"
                )
                raise ValueError(msg)
        return value

    @model_validator(mode="after")
    def _web_session_limits(self) -> Self:
        if self.web_session_idle_hours > self.web_session_max_age_hours:
            msg = (
                "LAWC_WEB_SESSION_IDLE_HOURS must not exceed LAWC_WEB_SESSION_MAX_AGE_HOURS "
                f"({self.web_session_idle_hours} > {self.web_session_max_age_hours})"
            )
            raise ValueError(msg)
        if self.env == "production" and not self.web_cookie_secure:
            msg = (
                "LAWC_ENV=production but LAWC_WEB_COOKIE_SECURE is off: the session cookie "
                "must only travel over https"
            )
            raise ValueError(msg)
        plain = sorted(o for o in self.web_allowed_origin_set if o.startswith("http://"))
        if self.env == "production" and plain:
            msg = (
                f"LAWC_ENV=production but LAWC_WEB_ALLOWED_ORIGINS has plain http origins "
                f"({', '.join(plain)}): production accepts only https origins"
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _production_needs_real_credentials(self) -> Self:
        if self.env != "production":
            return self
        local = [
            name
            for name, used in (
                ("LAWC_DATABASE_URL", self.database_url == LOCAL_DATABASE_URL),
                ("LAWC_S3_ACCESS_KEY_ID", self.s3_access_key_id == LOCAL_S3_ACCESS_KEY_ID),
                (
                    "LAWC_S3_SECRET_ACCESS_KEY",
                    self.s3_secret_access_key.get_secret_value() == LOCAL_S3_SECRET_ACCESS_KEY,
                ),
            )
            if used
        ]
        if local:
            msg = f"LAWC_ENV=production but these still hold local-only values: {', '.join(local)}"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _production_needs_the_client_ip_header(self) -> Self:
        if self.env == "production" and not self.web_client_ip_header.strip():
            msg = (
                "LAWC_ENV=production but LAWC_WEB_CLIENT_IP_HEADER is not set: sign-in "
                "throttling would count every caller as the proxy's address, so a few wrong "
                "passwords from anyone would pause sign-in for everyone. Set "
                "LAWC_WEB_CLIENT_IP_HEADER=CF-Connecting-IP in the deployment's lawc.env "
                "(behind the Cloudflare tunnel), or name the header your proxy puts the "
                "client's address in"
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _github_app_complete(self) -> Self:
        app = {
            "LAWC_HEALER_GITHUB_APP_ID": self.healer_github_app_id,
            "LAWC_HEALER_GITHUB_INSTALLATION_ID": self.healer_github_installation_id,
            "LAWC_HEALER_GITHUB_APP_PRIVATE_KEY_FILE": self.healer_github_app_private_key_file,
        }
        missing = [name for name, value in app.items() if not value]
        if missing and len(missing) < len(app):
            msg = (
                f"the GitHub App needs all three of {', '.join(app)}; missing: {', '.join(missing)}"
            )
            raise ValueError(msg)
        for name in ("LAWC_HEALER_GITHUB_APP_ID", "LAWC_HEALER_GITHUB_INSTALLATION_ID"):
            if app[name] and not app[name].isdigit():
                msg = f"{name} must be a number, as GitHub shows it"
                raise ValueError(msg)
        return self

    @property
    def github_app_configured(self) -> bool:
        """Whether the healer's GitHub App is set up (`_github_app_complete` checks all three)."""
        return bool(self.healer_github_app_id)

    @property
    def digest_missing(self) -> list[str]:
        """The settings that the daily email still needs, by their names."""
        needed = {
            "LAWC_DIGEST_RESEND_API_KEY": self.digest_resend_api_key.get_secret_value(),
            "LAWC_DIGEST_FROM": self.digest_from,
            "LAWC_DIGEST_TO": self.digest_to,
        }
        return [name for name, value in needed.items() if not value.strip()]

    @property
    def digest_configured(self) -> bool:
        """Whether the daily email is sent."""
        return not self.digest_missing

    @property
    def topics_source_set(self) -> frozenset[str]:
        """`topics_sources` as a set of source keys."""
        return frozenset(_split(self.topics_sources))

    @property
    def topics_configured(self) -> bool:
        """Whether documents get topics."""
        return bool(self.topics_jev_api_key.get_secret_value().strip() and self.topics_source_set)

    @property
    def web_allowed_origin_set(self) -> frozenset[str]:
        """`web_allowed_origins` as a set of lowercase origins."""
        return frozenset(entry.lower() for entry in _split(self.web_allowed_origins))

    @property
    def demo_login_allowed(self) -> bool:
        """Whether `env` is `local`. The default is `production`, so only a LAWC_ENV=local
        that was given makes it true.

        A seed or a check of a demo credential uses `demo_credentials_allowed`, which
        says so explicitly (LAWC_ENV set, and `local`).
        """
        return self.env == "local"

    @property
    def env_declared(self) -> bool:
        """Whether LAWC_ENV was given (environment, `.env` or an argument), not defaulted."""
        return "env" in self.model_fields_set

    @property
    def demo_credentials_allowed(self) -> bool:
        """Whether the demo credentials may be seeded and accepted: the demo API key, and
        W17's demo sign-in.

        True only when LAWC_ENV=local was set explicitly: in the environment, in `.env`
        (as `.env.example` does) or as an argument. A missing LAWC_ENV counts as not
        local, so a deployment that forgets it refuses these public credentials.
        """
        return self.env_declared and self.env == "local"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings, read once."""
    return Settings()

"""Typed settings, read from `LAWC_*` environment variables and a local `.env` file.

Defaults point at the local Compose stack as seen from the host (`make up`), so tests and
host-side commands work after `cp .env.example .env`. Inside Compose, `docker-compose.yml`
overrides the host names (`postgres`, `garage`).
"""

import re
from decimal import Decimal
from functools import lru_cache
from typing import Literal, Self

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
_WEBHOOK_KEY_PATTERN = re.compile(r"^whsk_[A-Za-z0-9+/]{43}=$")


class Settings(BaseSettings):
    """Every runtime setting the service reads. One instance per process (`get_settings`)."""

    model_config = SettingsConfigDict(
        env_prefix="LAWC_",
        env_file=".env",
        env_file_encoding="utf-8",
        # `.env` also holds Compose-only keys (POSTGRES_*, GARAGE_*): skip them.
        extra="ignore",
    )

    # The default keeps tests and host-side tools on the local stack. It is not a
    # declaration: anything that opens a demo credential needs `LAWC_ENV=local` set
    # explicitly (`demo_credentials_allowed`), so a deployment that forgets LAWC_ENV
    # does not get them.
    env: Environment = "local"
    log_level: LogLevel = "INFO"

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
    worker_interval_seconds: float = Field(default=30.0, gt=0)

    # Health checks (W10): what makes a run quarantined. docs/health.md §4 and §5 explain each.
    health_baseline_days: int = Field(default=28, ge=1)
    health_baseline_min_runs: int = Field(default=3, ge=1)
    health_volume_min_ratio: float = Field(default=0.6, gt=0, lt=1)
    health_volume_z: float = Field(default=3.5, gt=0)
    health_null_rate_max: float = Field(default=0.2, ge=0, lt=1)
    health_parse_failure_rate_max: float = Field(default=0.05, ge=0, lt=1)
    health_fetch_failure_rate_max: float = Field(default=0.2, ge=0, lt=1)

    # The API (W13): docs/api.md §3 and §4. A key without a quota of its own may make this
    # many counted requests per UTC day. The contact is named in every 401's "how to get a
    # key" sentence; a deployment sets it to a real address.
    api_default_daily_quota: int = Field(default=1000, ge=1)
    api_access_contact: str = Field(default="the person who invited you to the beta", min_length=1)

    # The standard local demo login (see CLAUDE.md). `lawc keys demo` seeds the demo API
    # key (docs/api.md §9), W17 the web sign-in; every seed, and the API before it accepts
    # the demo key, checks `demo_credentials_allowed` first.
    demo_email: str = "demo@example.com"
    demo_password: SecretStr = SecretStr("demo-password")
    demo_username: str = "demo"

    # The repair agent (W11): docs/repair-agent.md §8. Off until the owner switches it on.
    # The API key belongs to the egress proxy alone: `healer_api_key_file` is the path, on
    # the Docker host, of the file the home server's secret store deploys; nothing here
    # reads it. Caps in US dollars; a session reserves its whole cap before it starts.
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
    healer_max_turns: int = Field(default=60, ge=1)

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
    def _session_cap_within_monthly_cap(self) -> Self:
        if self.healer_session_cap_usd > self.healer_monthly_cap_usd:
            msg = (
                "LAWC_HEALER_SESSION_CAP_USD must not exceed LAWC_HEALER_MONTHLY_CAP_USD "
                f"({self.healer_session_cap_usd} > {self.healer_monthly_cap_usd})"
            )
            raise ValueError(msg)
        return self

    @property
    def demo_login_allowed(self) -> bool:
        """Whether `env` is `local`, which is also the default.

        Not enough on its own to seed or accept a demo credential: those check
        `demo_credentials_allowed`, which also needs LAWC_ENV set explicitly.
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

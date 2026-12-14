"""Tests for lawc.config: typed settings read from LAWC_* variables and `.env`."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from lawc.config import Settings, get_settings


def test_defaults_point_at_the_local_stack() -> None:
    settings = Settings(_env_file=None)
    assert settings.env == "local"
    assert settings.log_level == "INFO"
    assert settings.metrics_port == 9100
    assert settings.api_port == 8000
    assert settings.database_url.startswith("postgresql+psycopg://")
    assert "localhost:15432" in settings.database_url
    assert settings.s3_endpoint_url == "http://localhost:3900"
    assert settings.s3_region == "garage"
    assert settings.s3_bucket == "lawc-raw"


def test_reads_prefixed_environment_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAWC_LOG_LEVEL", "DEBUG")
    monkeypatch.setenv("LAWC_METRICS_PORT", "9200")
    monkeypatch.setenv("LAWC_DATABASE_URL", "postgresql+psycopg://u:p@db:5432/x")
    monkeypatch.setenv("LAWC_S3_BUCKET", "other")
    settings = Settings(_env_file=None)
    assert settings.log_level == "DEBUG"
    assert settings.metrics_port == 9200
    assert settings.database_url == "postgresql+psycopg://u:p@db:5432/x"
    assert settings.s3_bucket == "other"


def test_unprefixed_variables_are_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOG_LEVEL", "DEBUG")
    assert Settings(_env_file=None).log_level == "INFO"


def test_reads_dotenv_file_and_ignores_foreign_keys(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "LAWC_LOG_LEVEL=WARNING\nPOSTGRES_USER=lawc\nGARAGE_ADMIN_TOKEN=x\n",
        encoding="utf-8",
    )
    settings = Settings(_env_file=env_file)
    assert settings.log_level == "WARNING"


def test_rejects_unknown_log_level(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAWC_LOG_LEVEL", "LOUD")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_rejects_out_of_range_port(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAWC_METRICS_PORT", "70000")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_rejects_non_postgres_database_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAWC_DATABASE_URL", "mysql://u:p@db/x")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_secrets_are_not_shown_in_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAWC_S3_SECRET_ACCESS_KEY", "very-secret-value")
    monkeypatch.setenv("LAWC_DATABASE_URL", "postgresql+psycopg://u:db-password@db:5432/x")
    settings = Settings(_env_file=None)
    assert "very-secret-value" not in repr(settings)
    assert "db-password" not in repr(settings)
    assert settings.s3_secret_access_key.get_secret_value() == "very-secret-value"


def test_demo_login_is_the_standard_one_and_local_only(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(_env_file=None)
    assert settings.demo_email == "demo@example.com"
    assert settings.demo_password.get_secret_value() == "demo-password"
    assert settings.demo_username == "demo"
    assert settings.demo_login_allowed is True

    assert Settings(_env_file=None, env="test").demo_login_allowed is False


def test_get_settings_is_cached() -> None:
    assert get_settings() is get_settings()


def test_production_refuses_the_local_only_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LAWC_ENV", "production")
    with pytest.raises(ValidationError, match="local-only"):
        Settings(_env_file=None)

    monkeypatch.setenv("LAWC_DATABASE_URL", "postgresql+psycopg://lawc:real@db:5432/lawc")
    monkeypatch.setenv("LAWC_S3_ACCESS_KEY_ID", "GKaaaaaaaaaaaaaaaaaaaaaaaa")
    monkeypatch.setenv("LAWC_S3_SECRET_ACCESS_KEY", "a-real-secret")
    assert Settings(_env_file=None).env == "production"


# LAWC_* keys in .env.example that only Compose reads (host port mappings).
COMPOSE_ONLY_KEYS = {
    "LAWC_POSTGRES_HOST_PORT",
    "LAWC_GARAGE_S3_HOST_PORT",
    "LAWC_API_HOST_PORT",
    "LAWC_WORKER_METRICS_HOST_PORT",
}


def test_env_example_matches_the_settings_defaults() -> None:
    env_example = Path(__file__).resolve().parents[1] / ".env.example"
    pairs = [
        line.split("=", 1)
        for line in env_example.read_text(encoding="utf-8").splitlines()
        if line.startswith("LAWC_")
    ]
    defaults = Settings(_env_file=None)
    for key, value in pairs:
        if key in COMPOSE_ONLY_KEYS:
            continue
        field = key.removeprefix("LAWC_").lower()
        assert field in Settings.model_fields, f"{key} in .env.example is not a setting"
        default = getattr(defaults, field)
        if hasattr(default, "get_secret_value"):
            default = default.get_secret_value()
        assert str(default) == value, f"{key}: .env.example has {value!r}, code has {default!r}"

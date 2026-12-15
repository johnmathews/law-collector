"""Tests for lawc.config: typed settings read from LAWC_* variables and `.env`."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from lawc.api.auth import demo_key_refusal
from lawc.config import LOCAL_DATABASE_URL, Settings, get_settings


def test_defaults_point_at_the_local_stack() -> None:
    settings = Settings(_env_file=None)
    assert settings.env == "test"  # tests/conftest.py sets it; the default is production
    assert settings.log_level == "INFO"
    assert settings.metrics_port == 9100
    assert settings.api_port == 8000
    assert settings.api_metrics_port == 9102  # W18: the API's /metrics, off the app port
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
    settings = Settings(_env_file=None, env="local")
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
        if key == "LAWC_ENV":  # declared local on purpose; the default is production (below)
            continue
        field = key.removeprefix("LAWC_").lower()
        assert field in Settings.model_fields, f"{key} in .env.example is not a setting"
        default = getattr(defaults, field)
        if hasattr(default, "get_secret_value"):
            default = default.get_secret_value()
        assert str(default) == value, f"{key}: .env.example has {value!r}, code has {default!r}"


# --- W18: LAWC_ENV defaults to production -------------------------------------------- #


def test_without_lawc_env_the_settings_are_production(monkeypatch: pytest.MonkeyPatch) -> None:
    # tests/conftest.py sets LAWC_ENV=test for the test process; a deployment has no such
    # help. Real credentials, so only the default is under test.
    monkeypatch.delenv("LAWC_ENV", raising=False)
    monkeypatch.setenv("LAWC_DATABASE_URL", "postgresql+psycopg://lawc:real@db:5432/lawc")
    monkeypatch.setenv("LAWC_S3_ACCESS_KEY_ID", "GKaaaaaaaaaaaaaaaaaaaaaaaa")
    monkeypatch.setenv("LAWC_S3_SECRET_ACCESS_KEY", "a-real-secret")
    settings = Settings(_env_file=None)
    assert settings.env == "production"
    assert settings.env_declared is False
    assert settings.demo_login_allowed is False
    assert settings.demo_credentials_allowed is False


@pytest.mark.parametrize("database_url", [None, LOCAL_DATABASE_URL])
def test_without_lawc_env_the_local_database_url_is_refused(
    monkeypatch: pytest.MonkeyPatch, database_url: str | None
) -> None:
    # A deployment that forgets LAWC_ENV and the database URL (the default) or copies the
    # local one does not start: the W1 check applies, as with LAWC_ENV=production.
    monkeypatch.delenv("LAWC_ENV", raising=False)
    if database_url is not None:
        monkeypatch.setenv("LAWC_DATABASE_URL", database_url)
    monkeypatch.setenv("LAWC_S3_ACCESS_KEY_ID", "GKaaaaaaaaaaaaaaaaaaaaaaaa")
    monkeypatch.setenv("LAWC_S3_SECRET_ACCESS_KEY", "a-real-secret")
    with pytest.raises(ValidationError, match=r"LAWC_ENV=production .*LAWC_DATABASE_URL"):
        Settings(_env_file=None)


def test_env_example_declares_local_although_the_default_is_production() -> None:
    env_example = Path(__file__).resolve().parents[1] / ".env.example"
    lines = env_example.read_text(encoding="utf-8").splitlines()
    assert "LAWC_ENV=local" in lines
    assert Settings.model_fields["env"].default == "production"


def test_the_test_process_is_not_local_so_no_demo_credential_opens() -> None:
    # tests/conftest.py declares LAWC_ENV=test for every test. Neither the demo login nor
    # the demo key opens in it unless a test sets `local` itself; the API's refusal of the
    # key with these settings: tests/api/test_api_demo_key.py.
    settings = get_settings()
    assert (settings.env, settings.env_declared) == ("test", True)
    assert settings.demo_login_allowed is False
    assert settings.demo_credentials_allowed is False
    assert demo_key_refusal(settings) == "LAWC_ENV=test"
    local = Settings(_env_file=None, env="local")
    assert (local.demo_credentials_allowed, demo_key_refusal(local)) == (True, None)

"""Tests for lawc.config: typed settings read from LAWC_* variables and `.env`."""

from pathlib import Path
from typing import Any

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


@pytest.mark.parametrize("name", ["uk_fca_handbook_api_key", "s3_secret_access_key"])
def test_a_settings_error_prints_no_secret(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    """Pydantic prints what it was given, and the process that cannot start prints that."""
    monkeypatch.setenv(f"LAWC_{name.upper()}", "MADE-UP-KEY")
    for wrong in ({"env": "production"}, {"metrics_port": "many"}, {"log_level": "LOUD"}):
        with pytest.raises(ValidationError) as caught:
            Settings.model_validate({name: "MADE-UP-KEY", **wrong})
        assert "MADE-UP" not in f"{caught.value!s}{caught.value!r}"
        assert "P-KEY" not in f"{caught.value!s}{caught.value!r}"


def test_the_portals_settings_are_optional(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = Settings(_env_file=None)
    assert settings.fetch_contact == ""
    assert settings.uk_fca_handbook_api_key.get_secret_value() == ""
    monkeypatch.setenv("LAWC_UK_FCA_HANDBOOK_API_KEY", "MADE-UP-KEY")
    monkeypatch.setenv("LAWC_FETCH_CONTACT", "crawler@example.org")
    settings = Settings(_env_file=None)
    assert settings.uk_fca_handbook_api_key.get_secret_value() == "MADE-UP-KEY"
    assert settings.fetch_contact == "crawler@example.org"
    assert "MADE-UP-KEY" not in repr(settings)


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
    monkeypatch.setenv("LAWC_WEB_CLIENT_IP_HEADER", "CF-Connecting-IP")
    assert Settings(_env_file=None).env == "production"


# LAWC_* keys in .env.example that only Compose reads (host port mappings).
COMPOSE_ONLY_KEYS = {
    "LAWC_POSTGRES_HOST_PORT",
    "LAWC_GARAGE_S3_HOST_PORT",
    "LAWC_API_HOST_PORT",
    "LAWC_WORKER_METRICS_HOST_PORT",
}

# LAWC_* keys .env.example sets to a local value on purpose, unlike the default:
# LAWC_ENV (the default is production) and the web cookie's Secure flag (the local stack
# serves plain http; production refuses it off).
LOCAL_ONLY_VALUES = {"LAWC_ENV": "local", "LAWC_WEB_COOKIE_SECURE": "False"}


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
        if key in LOCAL_ONLY_VALUES:  # declared for the local stack on purpose (below)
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
    monkeypatch.setenv("LAWC_WEB_CLIENT_IP_HEADER", "CF-Connecting-IP")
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


def test_env_example_sets_the_local_only_values() -> None:
    env_example = Path(__file__).resolve().parents[1] / ".env.example"
    lines = env_example.read_text(encoding="utf-8").splitlines()
    for key, value in LOCAL_ONLY_VALUES.items():
        assert f"{key}={value}" in lines, key
    assert Settings.model_fields["web_cookie_secure"].default is True


# --- W17: accounts and the web app ----------------------------------------------------- #


def test_web_and_account_defaults() -> None:
    settings = Settings(_env_file=None)
    assert settings.web_session_max_age_hours == 336
    assert settings.web_session_idle_hours == 24
    assert settings.web_cookie_secure is True
    assert settings.web_allowed_origins == ""
    assert settings.web_allowed_origin_set == frozenset()
    assert settings.web_client_ip_header == ""
    assert settings.account_login_max_failures == 5
    assert settings.account_login_ip_max_failures == 20
    assert settings.account_login_window_seconds == 900
    assert settings.account_max_keys == 10


def test_production_refuses_a_session_cookie_without_secure() -> None:
    real: dict[str, Any] = {
        "database_url": "postgresql+psycopg://lawc:real@db:5432/lawc",
        "s3_access_key_id": "GKaaaaaaaaaaaaaaaaaaaaaaaa",
        "s3_secret_access_key": "a-real-secret",
        "web_client_ip_header": "CF-Connecting-IP",
    }
    with pytest.raises(ValidationError, match="LAWC_WEB_COOKIE_SECURE"):
        Settings(_env_file=None, env="production", web_cookie_secure=False, **real)
    assert Settings(_env_file=None, env="production", **real).web_cookie_secure is True
    for env in ("local", "test"):
        assert Settings(_env_file=None, env=env, web_cookie_secure=False).web_cookie_secure is False


def test_the_idle_timeout_may_not_exceed_the_session_lifetime() -> None:
    with pytest.raises(ValidationError, match="LAWC_WEB_SESSION_IDLE_HOURS"):
        Settings(_env_file=None, web_session_max_age_hours=12, web_session_idle_hours=13)
    settings = Settings(_env_file=None, web_session_max_age_hours=12, web_session_idle_hours=12)
    assert settings.web_session_idle_hours == 12


def test_allowed_origins_are_scheme_and_host_only() -> None:
    settings = Settings(
        _env_file=None, web_allowed_origins=" http://localhost:5173 , https://App.Example.com "
    )
    assert settings.web_allowed_origin_set == frozenset(
        {"http://localhost:5173", "https://app.example.com"}
    )
    for bad in ("localhost:5173", "https://a.example/path", "ftp://a.example", "https://"):
        with pytest.raises(ValidationError, match="LAWC_WEB_ALLOWED_ORIGINS"):
            Settings(_env_file=None, web_allowed_origins=bad)


def test_production_refuses_plain_http_allowed_origins() -> None:
    real: dict[str, Any] = {
        "env": "production",
        "database_url": "postgresql+psycopg://lawc:real@db:5432/lawc",
        "s3_access_key_id": "GKaaaaaaaaaaaaaaaaaaaaaaaa",
        "s3_secret_access_key": "a-real-secret",
        "web_client_ip_header": "CF-Connecting-IP",
    }
    with pytest.raises(ValidationError, match="LAWC_WEB_ALLOWED_ORIGINS"):
        Settings(_env_file=None, web_allowed_origins="https://a.example, http://b.example", **real)
    allowed = Settings(_env_file=None, web_allowed_origins="https://a.example", **real)
    assert allowed.web_allowed_origin_set == frozenset({"https://a.example"})
    assert Settings(_env_file=None, web_allowed_origins="http://localhost:5173").env == "test"


def test_sign_in_hashing_and_the_per_email_limit_have_defaults() -> None:
    settings = Settings(_env_file=None)
    assert settings.account_password_hash_concurrency == 2
    assert settings.account_login_email_max_failures == 50


# --- #36: production needs the trusted proxy's client-IP header -------------------------- #

REAL_PRODUCTION: dict[str, Any] = {
    "env": "production",
    "database_url": "postgresql+psycopg://lawc:real@db:5432/lawc",
    "s3_access_key_id": "GKaaaaaaaaaaaaaaaaaaaaaaaa",
    "s3_secret_access_key": "a-real-secret",
}


def test_production_refuses_to_start_without_the_client_ip_header() -> None:
    # Unset, sign-in throttling would count every caller as the proxy's one address.
    with pytest.raises(ValidationError) as refused:
        Settings(_env_file=None, **REAL_PRODUCTION)
    message = str(refused.value)
    assert "LAWC_WEB_CLIENT_IP_HEADER" in message
    assert "proxy's address" in message
    assert "CF-Connecting-IP" in message
    assert "lawc.env" in message  # where the operator puts it


def test_production_refuses_a_client_ip_header_of_only_spaces() -> None:
    with pytest.raises(ValidationError, match="LAWC_WEB_CLIENT_IP_HEADER"):
        Settings(_env_file=None, web_client_ip_header="   ", **REAL_PRODUCTION)


def test_production_starts_with_the_client_ip_header() -> None:
    settings = Settings(_env_file=None, web_client_ip_header="CF-Connecting-IP", **REAL_PRODUCTION)
    assert (settings.env, settings.web_client_ip_header) == ("production", "CF-Connecting-IP")


@pytest.mark.parametrize("env", ["local", "test"])
def test_local_and_test_start_without_the_client_ip_header(env: str) -> None:
    assert Settings(_env_file=None, env=env).web_client_ip_header == ""


PRODUCTION_ENVIRONMENT = {
    "LAWC_ENV": "production",
    "LAWC_DATABASE_URL": "postgresql+psycopg://lawc:real@db:5432/lawc",
    "LAWC_S3_ACCESS_KEY_ID": "GKaaaaaaaaaaaaaaaaaaaaaaaa",
    "LAWC_S3_SECRET_ACCESS_KEY": "a-real-secret",
}


@pytest.mark.parametrize("header", ["CF-Connecting-IP", None])
def test_the_worker_role_starts_in_production_only_with_the_client_ip_header(
    monkeypatch: pytest.MonkeyPatch, header: str | None
) -> None:
    # The refusal is in the settings, so every role stops on it, not only the API: the
    # container's `lawc worker`, here with the real worker loop replaced.
    import lawc.cli

    started: list[Settings] = []

    async def fake_worker(settings: Settings) -> None:
        started.append(settings)

    monkeypatch.setattr(lawc.cli, "run_worker", fake_worker)
    monkeypatch.setattr(Settings, "model_config", {**Settings.model_config, "env_file": None})
    for name, value in PRODUCTION_ENVIRONMENT.items():
        monkeypatch.setenv(name, value)
    if header is None:
        monkeypatch.delenv("LAWC_WEB_CLIENT_IP_HEADER", raising=False)
    else:
        monkeypatch.setenv("LAWC_WEB_CLIENT_IP_HEADER", header)
    get_settings.cache_clear()
    try:
        if header is None:
            with pytest.raises(ValidationError, match="LAWC_WEB_CLIENT_IP_HEADER"):
                lawc.cli.main(["worker"])
            assert started == []
        else:
            assert lawc.cli.main(["worker"]) == 0
            assert [s.web_client_ip_header for s in started] == [header]
    finally:
        get_settings.cache_clear()

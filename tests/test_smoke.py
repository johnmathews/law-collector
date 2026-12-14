"""Smoke tests: the package imports, reports a version, and its entry point runs."""

import subprocess
import sys

import lawc


def test_package_has_a_version() -> None:
    assert isinstance(lawc.__version__, str)
    assert lawc.__version__ != ""


def test_modules_import() -> None:
    import lawc.cli
    import lawc.config
    import lawc.logging
    import lawc.metrics
    import lawc.roles

    assert lawc.config.Settings is not None
    assert lawc.logging.configure_logging is not None
    assert lawc.metrics.start_metrics_server is not None
    assert lawc.roles.create_app is not None
    assert lawc.cli.main is not None


def test_module_entry_point_prints_help() -> None:
    result = subprocess.run(
        [sys.executable, "-m", "lawc", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "api" in result.stdout
    assert "worker" in result.stdout

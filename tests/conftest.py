"""Shared test fixtures.

Every test runs with the developer's own ``LAWC_*`` environment removed and the settings
cache cleared, so a local ``.env`` or exported variable cannot change a test's outcome.

``LAWC_ENV`` defaults to ``production``, which refuses the local stack's credentials
(the settings defaults the tests connect with). So the test process runs with
``LAWC_ENV=test``: set here at import, before any session fixture builds ``Settings``
(each xdist worker imports this file in its own process), and again for each test after
the clean-up. A test of the default itself removes it (``monkeypatch.delenv``).
"""

import logging
import os
from collections.abc import Iterator

import pytest

TEST_ENV = "test"
KEYED_IN_TESTS = frozenset(
    {"api.example.test", "toy.example.test", "127.0.0.1", "publications.europa.eu"}
)
"""The portals that a test may give a made-up key (`lawc.config.PORTAL_KEYS`)."""

os.environ["LAWC_ENV"] = TEST_ENV


@pytest.fixture(autouse=True)
def _isolated_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from lawc.config import PORTAL_KEYS, Settings, get_settings

    for name in list(os.environ):
        if name.startswith("LAWC_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("LAWC_ENV", TEST_ENV)
    # `lawc.cli.main` names the process's connections with it. Set first, so that the end of
    # the test takes away what a command left.
    monkeypatch.setenv("PGAPPNAME", "")
    monkeypatch.delenv("PGAPPNAME")
    # Ignore any `.env` file, so a developer's local values cannot leak into a test.
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    monkeypatch.setitem(PORTAL_KEYS, "uk_fca_handbook_api_key", KEYED_IN_TESTS)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _restore_root_logger() -> Iterator[None]:
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)

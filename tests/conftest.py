"""Shared test fixtures.

Every test runs with the developer's own ``LAWC_*`` environment removed and the settings
cache cleared, so a local ``.env`` or exported variable cannot change a test's outcome.
"""

import logging
import os
from collections.abc import Iterator

import pytest


@pytest.fixture(autouse=True)
def _isolated_settings(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    from lawc.config import Settings, get_settings

    for name in list(os.environ):
        if name.startswith("LAWC_"):
            monkeypatch.delenv(name)
    # Ignore any `.env` file, so a developer's local values cannot leak into a test.
    monkeypatch.setitem(Settings.model_config, "env_file", None)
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

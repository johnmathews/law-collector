"""Fixtures for the collector tests: the toy source, and private copies of it to break."""

import shutil
from collections.abc import Callable
from pathlib import Path

import pytest

from lawc.collectors.registry import RegisteredSource, load_source_package

TOY_DIR = Path(__file__).resolve().parent / "toy_source"


@pytest.fixture
def toy() -> RegisteredSource:
    return load_source_package(TOY_DIR)


@pytest.fixture
def toy_copy(tmp_path: Path) -> Callable[[], RegisteredSource]:
    """Copy the toy package into tmp_path; calling the result loads the copy."""
    target = tmp_path / "toy_source"
    shutil.copytree(TOY_DIR, target, ignore=shutil.ignore_patterns("__pycache__"))

    def load() -> RegisteredSource:
        return load_source_package(target)

    return load

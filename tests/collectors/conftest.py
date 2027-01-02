"""Fixtures for the collector tests: the toy source, and private copies to break of it and of the
source with web pages."""

import shutil
from collections.abc import Callable
from functools import partial
from pathlib import Path

import pytest

from lawc.collectors.registry import RegisteredSource, load_source_package

TOY_DIR = Path(__file__).resolve().parent / "toy_source"
PAGE_DIR = Path(__file__).resolve().parent / "page_source"


@pytest.fixture
def toy() -> RegisteredSource:
    return load_source_package(TOY_DIR)


@pytest.fixture
def toy_copy(tmp_path: Path) -> Callable[[], RegisteredSource]:
    """Copy the toy package into tmp_path; calling the result loads the copy."""
    return _copy(TOY_DIR, tmp_path)


@pytest.fixture
def page_copy(tmp_path: Path) -> Callable[[], RegisteredSource]:
    """The same of the source with web pages."""
    return _copy(PAGE_DIR, tmp_path)


def _copy(package: Path, tmp_path: Path) -> Callable[[], RegisteredSource]:
    target = tmp_path / package.name
    shutil.copytree(package, target, ignore=shutil.ignore_patterns("__pycache__"))
    return partial(load_source_package, target)

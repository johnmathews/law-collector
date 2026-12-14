"""The registry finds source packages, validates them and builds their collectors."""

import shutil
from pathlib import Path

import pytest

from lawc.collectors.base import BaseCollector, NetworkDisabledError, SourceHttp
from lawc.collectors.registry import (
    RegisteredSource,
    Registry,
    RegistryError,
    UnknownSourceError,
    load_source_package,
)

TOY_DIR = Path(__file__).resolve().parent / "toy_source"


def test_the_toy_package_loads(toy: RegisteredSource) -> None:
    assert toy.key == "toy_source"
    assert toy.config.enabled is False
    assert issubclass(toy.collector_class, BaseCollector)
    assert toy.fixtures_dir == TOY_DIR / "fixtures"


def test_a_collector_is_built_offline_by_default(toy: RegisteredSource) -> None:
    collector = toy.create()
    assert collector.config is toy.config
    assert [route.name for route in collector.routes()] == ["changes", "all"]


async def test_an_offline_collector_cannot_fetch(toy: RegisteredSource) -> None:
    collector = toy.create(SourceHttp.offline())
    with pytest.raises(NetworkDisabledError):
        await collector.http.get("https://toy.example.test/changes")


def test_discover_skips_the_template_and_private_packages() -> None:
    keys = Registry.discover().keys()
    assert "template_source" not in keys
    assert all(not key.startswith("_") for key in keys)


def test_registry_lookup_and_enabled_filter(toy: RegisteredSource) -> None:
    registry = Registry([toy])
    assert registry.get("toy_source") is toy
    assert list(registry) == [toy]
    assert len(registry) == 1
    assert registry.enabled() == []
    with pytest.raises(UnknownSourceError, match="toy_source"):
        registry.get("nope")


def test_two_sources_with_one_key_are_refused(toy: RegisteredSource) -> None:
    with pytest.raises(RegistryError, match="twice"):
        Registry([toy, toy])


def _copy(tmp_path: Path, name: str = "toy_source") -> Path:
    target = tmp_path / name
    shutil.copytree(TOY_DIR, target, ignore=shutil.ignore_patterns("__pycache__"))
    return target


def test_the_key_must_match_the_package_name(tmp_path: Path) -> None:
    with pytest.raises(RegistryError, match="key 'toy_source' does not match"):
        load_source_package(_copy(tmp_path, "other_name"))


def test_a_package_without_source_toml_is_refused(tmp_path: Path) -> None:
    target = _copy(tmp_path)
    (target / "source.toml").unlink()
    with pytest.raises(RegistryError, match=r"source\.toml"):
        load_source_package(target)


def test_a_package_without_a_collector_is_refused(tmp_path: Path) -> None:
    target = _copy(tmp_path)
    (target / "__init__.py").write_text('"""No collector here."""\n', encoding="utf-8")
    with pytest.raises(RegistryError, match="COLLECTOR"):
        load_source_package(target)


def test_a_collector_must_subclass_base_collector(tmp_path: Path) -> None:
    target = _copy(tmp_path)
    (target / "__init__.py").write_text("COLLECTOR = dict\n", encoding="utf-8")
    with pytest.raises(RegistryError, match="BaseCollector"):
        load_source_package(target)


def test_an_invalid_source_toml_names_the_file(tmp_path: Path) -> None:
    target = _copy(tmp_path)
    toml = target / "source.toml"
    toml.write_text(toml.read_text(encoding="utf-8") + "\nbogus = 1\n", encoding="utf-8")
    with pytest.raises(RegistryError, match=r"source\.toml"):
        load_source_package(target)


def test_discover_finds_packages_in_a_directory(tmp_path: Path) -> None:
    _copy(tmp_path)
    (tmp_path / "_private").mkdir()
    (tmp_path / "not_a_package").mkdir()
    registry = Registry.discover_dir(tmp_path)
    assert registry.keys() == ["toy_source"]

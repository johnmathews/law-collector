"""The registry finds source packages, validates them and builds their collectors."""

import re
import shutil
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from lawc.collectors.base import (
    BaseCollector,
    CollectorError,
    DocRef,
    DocRefKind,
    NetworkDisabledError,
    RawSnapshot,
    SourceHttp,
)
from lawc.collectors.contract import ASYNC_CHECKS, CHECKS, ContractError, check_fixtures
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


def without_reader(tmp_path: Path, *, collect_only: bool) -> Path:
    """The toy source as a new source starts: no `parse`, no fixtures, no schema versions."""
    target = _copy(tmp_path)
    shutil.rmtree(target / "fixtures")
    toml = (target / "source.toml").read_text()
    versions = re.search(r"(?m)^schema_versions = .*$", toml)
    assert versions is not None
    if collect_only:
        toml = toml.replace(versions.group(), "schema_versions = []\ncollect_only = true")
    (target / "source.toml").write_text(toml)
    code = (target / "collector.py").read_text()
    code = code.replace("class ToyCollector(BaseCollector)", "class ToyCollector(Without)")
    code = code.replace("    def parse(self", "    def _later(self")
    code = code.replace(
        '"""\n\n',
        '"""\n\nfrom lawc.collectors.base import CollectorWithoutReader as Without\n',
        1,
    )
    (target / "collector.py").write_text(code)
    return target


async def test_a_source_that_only_keeps_copies_passes_the_contract_without_a_reader(
    tmp_path: Path,
) -> None:
    source = load_source_package(without_reader(tmp_path, collect_only=True))
    for check in CHECKS:
        check(source)
    for check_async in ASYNC_CHECKS:
        await check_async(source)
    ref = DocRef(kind=DocRefKind.DOCUMENT, native_id="A", url="https://toy.example.test/docs/A")
    raw = RawSnapshot.from_bytes(
        ref, b"{}", source_url="https://toy.example.test/docs/A", retrieved_at=datetime.now(UTC)
    )
    with pytest.raises(CollectorError, match="toy_source has no reader yet, so A cannot be read"):
        source.create().parse(raw)


def test_a_source_that_only_keeps_copies_still_has_to_pass_the_other_checks(tmp_path: Path) -> None:
    target = without_reader(tmp_path, collect_only=True)
    toml = target / "source.toml"
    toml.write_text(toml.read_text().replace('[hosts."toy.example.test"', '[hosts."other.test"'))
    with pytest.raises((ContractError, RegistryError), match=r"toy\.example\.test"):
        for check in CHECKS:
            check(load_source_package(target))


def test_a_source_without_a_reader_cannot_publish(tmp_path: Path) -> None:
    """So nobody takes `collect_only` away before the reader is there."""
    with pytest.raises(RegistryError, match=r"ToyCollector has no reader.*collect_only = true"):
        load_source_package(without_reader(tmp_path, collect_only=False))


def test_the_copies_of_a_source_without_a_reader_cannot_be_read(tmp_path: Path) -> None:
    target = without_reader(tmp_path, collect_only=True)
    toml = target / "source.toml"
    text = toml.read_text().replace("schema_versions = []", 'schema_versions = ["toy-1"]')
    toml.write_text(text.replace("collect_only = true", "collect_only = true\nread_copies = true"))
    with pytest.raises(RegistryError, match=r"ToyCollector has no reader.*without read_copies"):
        load_source_package(target)


def test_a_source_whose_copies_are_read_needs_its_fixtures(tmp_path: Path) -> None:
    """Clients get what its reader makes."""
    target = _copy(tmp_path)
    shutil.rmtree(target / "fixtures")
    toml = target / "source.toml"
    toml.write_text("collect_only = true\n" + toml.read_text())
    check_fixtures(load_source_package(target))
    toml.write_text("read_copies = true\n" + toml.read_text())
    with pytest.raises(ContractError, match="needs at least one golden fixture"):
        check_fixtures(load_source_package(target))


def test_clients_do_not_see_a_source_that_only_keeps_copies(toy: RegisteredSource) -> None:
    hidden = replace(toy, config=toy.config.model_copy(update={"collect_only": True}))
    assert Registry([hidden]).keys() == ["toy_source"]
    assert Registry([hidden]).public().keys() == []
    read = replace(hidden, config=hidden.config.model_copy(update={"read_copies": True}))
    assert Registry([read]).public().keys() == ["toy_source"]
    assert Registry([toy]).public().keys() == ["toy_source"]


def test_discover_finds_packages_in_a_directory(tmp_path: Path) -> None:
    _copy(tmp_path)
    (tmp_path / "_private").mkdir()
    (tmp_path / "not_a_package").mkdir()
    registry = Registry.discover_dir(tmp_path)
    assert registry.keys() == ["toy_source"]

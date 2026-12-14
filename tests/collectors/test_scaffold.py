"""`lawc new-source <name>` copies the template into a package that passes the contract suite."""

from pathlib import Path

import pytest

from lawc.collectors.contract import check_contract
from lawc.collectors.registry import Registry, load_source_package
from lawc.collectors.scaffold import ScaffoldError, scaffold_source


async def test_a_scaffolded_package_passes_the_contract_suite(tmp_path: Path) -> None:
    target = scaffold_source("demo", tmp_path)
    assert target == tmp_path / "demo"
    source = load_source_package(target)
    assert source.key == "demo"
    assert source.collector_class.__name__ == "DemoCollector"
    await check_contract(source)


def test_the_scaffold_is_disabled_until_its_author_enables_it(tmp_path: Path) -> None:
    source = load_source_package(scaffold_source("nl_example", tmp_path))
    assert source.config.enabled is False
    assert source.collector_class.__name__ == "NlExampleCollector"
    assert Registry.discover_dir(tmp_path).enabled() == []


def test_the_scaffold_has_no_template_names_left(tmp_path: Path) -> None:
    target = scaffold_source("eu_thing", tmp_path)
    for path in target.rglob("*"):
        if path.is_file() and path.suffix in {".py", ".toml", ".md"}:
            text = path.read_text(encoding="utf-8")
            assert "template_source" not in text, path
            assert "TemplateSource" not in text, path
    assert not list(target.rglob("__pycache__"))


@pytest.mark.parametrize(
    "name", ["Demo", "1demo", "demo-source", "_demo", "", "base", "registry", "class"]
)
def test_bad_names_are_refused(tmp_path: Path, name: str) -> None:
    with pytest.raises(ScaffoldError):
        scaffold_source(name, tmp_path)


def test_an_existing_package_is_never_overwritten(tmp_path: Path) -> None:
    scaffold_source("demo", tmp_path)
    marker = tmp_path / "demo" / "collector.py"
    marker.write_text("# my work\n", encoding="utf-8")
    with pytest.raises(ScaffoldError, match="already exists"):
        scaffold_source("demo", tmp_path)
    assert marker.read_text(encoding="utf-8") == "# my work\n"

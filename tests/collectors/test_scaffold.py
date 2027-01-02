"""`lawc new-source <name>` copies the template into a package that passes the contract suite."""

import shutil
from pathlib import Path

import pytest

from lawc.collectors.contract import (
    ContractError,
    check_contract,
    check_country,
    check_marks,
    check_nothing_left_to_do,
)
from lawc.collectors.registry import Registry, load_source_package
from lawc.collectors.scaffold import ScaffoldError, scaffold_source
from lawc.collectors.source_config import MAX_FIRST_BATCH
from lawc.runs.replay import replay_source

AUTHOR = Path(__file__).resolve().parent / "invented_source"
"""What the author of a new source writes over the scaffold: plain text, where words tell the text
in force from the earlier and the coming one."""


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


def test_the_scaffold_has_a_first_batch(tmp_path: Path) -> None:
    source = load_source_package(scaffold_source("gb_example", tmp_path))
    assert source.config.first_batch == MAX_FIRST_BATCH


def test_the_scaffold_has_no_template_names_left(tmp_path: Path) -> None:
    target = scaffold_source("eu_thing", tmp_path)
    for path in target.rglob("*"):
        if path.is_file() and path.suffix in {".py", ".toml", ".md"}:
            text = path.read_text(encoding="utf-8")
            assert "template_source" not in text, path
            assert "TemplateSource" not in text, path
    assert not list(target.rglob("__pycache__"))


@pytest.mark.parametrize(
    "name", ["Demo", "1demo", "demo-source", "_demo", "", "base", "registry", "marks", "class"]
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


def _fill_in(path: Path, **values: str) -> None:
    """Replace the line of each setting in a scaffold's `source.toml`."""
    text = path.read_text(encoding="utf-8")
    for key, value in values.items():
        old = [line for line in text.splitlines() if line.startswith(f"{key} = ")]
        text = text.replace(f"{old[-1]}\n", f"{key} = {value}\n")
    path.write_text(text, encoding="utf-8")


@pytest.mark.parametrize(
    "country",
    [
        {"jurisdiction": '"QO"', "country": '"Erewhon"', "timezone": '"Pacific/Auckland"'},
        {
            "jurisdiction": '"FI"',
            "country": '"Finland"',
            "timezone": '"Europe/Helsinki"',
            "enabled": "true",
        },
    ],
    ids=["an invented country", "a country that is enabled"],
)
async def test_a_new_format_of_a_new_country_needs_no_change_to_shared_code(
    tmp_path: Path, country: dict[str, str]
) -> None:
    target = scaffold_source("erewhon_acts", tmp_path)
    for example in (target / "fixtures").iterdir():
        example.unlink()
    for file in AUTHOR.rglob("*.*"):
        if "__pycache__" not in file.parts:
            shutil.copy(file, target / file.relative_to(AUTHOR))
    init = target / "__init__.py"
    init.write_text(init.read_text().replace("ErewhonActsCollector", "InventedCollector"))
    settings = target / "source.toml"
    _fill_in(settings, schema_versions='["plain-1"]', **country)
    settings.write_text(settings.read_text().replace("TODO", "Told by the portal"))
    source = load_source_package(target)
    with pytest.raises(ContractError):  # its author has not written the expected values yet
        await check_contract(source)
    replay_source(source, update=True)  # `lawc replay erewhon_acts --update`
    await check_contract(source)


def test_a_scaffold_that_is_not_filled_in_fails_once_its_country_is_named(tmp_path: Path) -> None:
    target = scaffold_source("demo", tmp_path)
    _fill_in(target / "source.toml", jurisdiction='"FI"', timezone='"Europe/Helsinki"')
    source = load_source_package(target)
    with pytest.raises(ContractError, match="country"):
        check_country(source)
    with pytest.raises(ContractError, match="a table"):
        check_marks(source)


def test_a_scaffold_that_is_enabled_says_what_is_left_to_write(tmp_path: Path) -> None:
    target = scaffold_source("demo", tmp_path)
    source = load_source_package(target)
    check_nothing_left_to_do(source)
    _fill_in(target / "source.toml", enabled="true")
    with pytest.raises(ContractError, match=r'demo is enabled.*holds = "TODO.*takedown = "TODO'):
        check_nothing_left_to_do(load_source_package(target))

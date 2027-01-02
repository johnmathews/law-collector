"""The generic suite: every source package must pass these, with no per-source test code.

It runs over every package under `src/lawc/collectors/` (W7, W8, W9 and any
`lawc new-source` scaffold), the `_template` itself, and two test-only sources: the toy
source and one with web pages for files. The checks
live in `lawc.collectors.contract`:

- the package loads: a valid `source.toml` whose key is the package name, a collector
  that subclasses `BaseCollector`;
- routes are listed and stay on hosts with a fetch policy;
- discovery streams (async generators), and backfill is declared by a route;
- an offline collector cannot fetch;
- fixtures exist, and every declared schema version has one;
- every work type of a fixture has an English name for the dashboards;
- its extents and kinds of provisions are declared in `source.toml`;
- a version that we date ourselves starts on the day of its retrieval;
- the golden replay matches every field value, with parse pure and deterministic (F24);
- its country has a name and a time zone;
- an enabled source has nothing left to do in its `source.toml`;
- it has a decision for each mark, its hard cases, and a count and a second reading that notice
  files broken on purpose (`lawc.collectors.contract_marks`; three sources are exempt by name).
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from lawc.collectors.contract import (
    ASYNC_CHECKS,
    CHECKS,
    ContractError,
    check_types_are_named,
    source_dirs,
)
from lawc.collectors.registry import RegisteredSource, load_source_package
from lawc.collectors.scaffold import COLLECTORS_DIR, TEMPLATE_DIR

TESTS = Path(__file__).resolve().parent


@dataclass(frozen=True, slots=True)
class Case:
    id: str
    path: Path
    # The template's key (`template_source`) is replaced when it is copied, so it does
    # not match its directory name.
    check_key: bool = True

    def load(self) -> RegisteredSource:
        return load_source_package(self.path, check_key=self.check_key)


# Loaded inside each test, so a broken package fails its own tests, not the collection.
CASES = [
    *(Case(id=path.name, path=path) for path in source_dirs(COLLECTORS_DIR)),
    Case(id="_template", path=TEMPLATE_DIR, check_key=False),
    Case(id="toy_source", path=TESTS / "toy_source"),
    Case(id="page_source", path=TESTS / "page_source"),
]
IDS = [case.id for case in CASES]


@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_the_package_loads(case: Case) -> None:
    source = case.load()
    assert source.collector_class.__module__.startswith(source.module)


@pytest.mark.parametrize("check", CHECKS, ids=[check.__name__ for check in CHECKS])
@pytest.mark.parametrize("case", CASES, ids=IDS)
def test_contract(case: Case, check: Callable[[RegisteredSource], None]) -> None:
    check(case.load())


@pytest.mark.parametrize("check", ASYNC_CHECKS, ids=[check.__name__ for check in ASYNC_CHECKS])
@pytest.mark.parametrize("case", CASES, ids=IDS)
async def test_contract_async(
    case: Case, check: Callable[[RegisteredSource], Awaitable[None]]
) -> None:
    await check(case.load())


def test_a_type_without_an_english_name_breaks_the_contract(
    toy_copy: Callable[[], RegisteredSource],
) -> None:
    source = toy_copy()
    check_types_are_named(source)
    path = source.path / "source.toml"
    path.write_text(
        path.read_text()
        .replace('gazette_publication = "Toy gazette item"', 'law = "Toy law"')
        .replace('gazette_publication = "publication"', 'law = "legislation"')
    )
    with pytest.raises(ContractError, match=r"no name for \['gazette_publication'\]"):
        check_types_are_named(toy_copy())


def test_the_suite_covers_the_template_and_the_test_sources() -> None:
    assert {"_template", "toy_source", "page_source"} <= set(IDS)

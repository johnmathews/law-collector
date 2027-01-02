"""The contract checks every source package must pass, run by the generic test suite.

`tests/collectors/test_contract.py` runs each check over every source package, the
`_template` and the toy source. They live here, not in the tests, so other code can run
them too: the scaffold test, and the repair agent's offline sandbox (W11). Each check
raises `ContractError` with a readable message, or returns None.
"""

import inspect
import re
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path

from lawc.collectors.base import (
    BaseCollector,
    NetworkDisabledError,
    NormalizedDocument,
    ParseError,
)
from lawc.collectors.contract_marks import (
    TO_DO,
    ContractError,
    check_broken_files,
    check_country,
    check_marks,
    check_second_reading,
    require,
)
from lawc.collectors.marks import day_of
from lawc.collectors.registry import RegisteredSource
from lawc.collectors.source_config import check_declared
from lawc.runs.replay import fixtures_of, format_report, replay_source


def _has_no_reader_yet(source: RegisteredSource) -> bool:
    """A source that only keeps daily copies needs no reader and no fixtures until these are read.
    The other checks hold for it as well: its requests are as real as any source's."""
    return not source.config.is_public


def check_routes(source: RegisteredSource) -> None:
    """Routes exist, have unique names, and contact only hosts with a fetch policy."""
    routes = list(source.create().routes())
    require(bool(routes), "routes() must list at least the primary route")
    names = [route.name for route in routes]
    require(len(names) == len(set(names)), f"route names repeat: {names}")
    for route in routes:
        require(bool(route.hosts), f"route {route.name} names no host")
        unknown = sorted(set(route.hosts) - set(source.config.hosts))
        require(not unknown, f"route {route.name} uses hosts without a [hosts] policy: {unknown}")


def check_discovery_is_streamed(source: RegisteredSource) -> None:
    """discover (and backfill, when overridden) are async generators, so a run streams."""
    cls = source.collector_class
    require(inspect.isasyncgenfunction(cls.discover), "discover must be an async generator")
    overrides_backfill = cls.backfill is not BaseCollector.backfill
    if overrides_backfill:
        require(inspect.isasyncgenfunction(cls.backfill), "backfill must be an async generator")
    backfill_routes = [route.name for route in source.create().routes() if route.backfill]
    require(
        overrides_backfill == bool(backfill_routes),
        "a collector that implements backfill marks its route(s) backfill=True, and only then",
    )


def check_fixtures(source: RegisteredSource) -> None:
    """At least one fixture parses to a document, each declared schema version has one, and
    each refused schema version has a `parse_error` fixture that the sniff names with it."""
    if _has_no_reader_yet(source):
        return
    collector = source.create()
    refused = set(source.config.refused_schema_versions)
    seen: set[str | None] = set()
    refused_seen: set[str | None] = set()
    for fixture in fixtures_of(source):
        expected = fixture.expected()
        if isinstance(expected, dict) and "parse_error" in expected:
            if refused:
                refused_seen.add(collector.declared_schema_version(fixture.raw_snapshot()))
            continue
        seen.add(collector.parse(fixture.raw_snapshot()).expression.schema_version)
    require(bool(seen), f"{source.fixtures_dir} needs at least one golden fixture that parses")
    missing = sorted(set(source.config.schema_versions) - seen)
    require(not missing, f"no fixture covers the declared schema versions {missing}")
    unrefused = sorted(refused - refused_seen)
    require(
        not unrefused,
        f"no parse_error fixture covers the refused schema versions {unrefused}",
    )


def check_golden_replay(source: RegisteredSource) -> None:
    """Every fixture parses, purely and deterministically, to exactly its expected values."""
    if _has_no_reader_yet(source):
        return
    results = replay_source(source)
    require(all(result.ok for result in results), "\n" + format_report(results))


async def check_offline_collectors_cannot_fetch(source: RegisteredSource) -> None:
    """Built offline (replay, the repair sandbox), a collector's HTTP refuses to run."""
    collector = source.create()
    url = next(iter(source.config.endpoints.values()), "https://example.invalid/")
    try:
        await collector.http.get(url)
    except NetworkDisabledError:
        return
    raise ContractError("an offline collector fetched")


def _documents(source: RegisteredSource) -> Iterator[tuple[str, NormalizedDocument]]:
    """Each fixture that parses, by name."""
    if _has_no_reader_yet(source):
        return
    collector = source.create()
    for fixture in fixtures_of(source):
        expected = fixture.expected()
        if not (isinstance(expected, dict) and "parse_error" in expected):
            yield fixture.name, collector.parse(fixture.raw_snapshot())


def check_types_are_named(source: RegisteredSource) -> None:
    """Every work type that a fixture parses to has an English name in `[about.types]`."""
    types = {document.work.type for _, document in _documents(source)}
    unnamed = sorted(types - set(source.config.about.types))
    require(not unnamed, f"[about.types] in source.toml has no name for {unnamed}")


def check_codes_are_declared(source: RegisteredSource) -> None:
    """Every extent and every kind of provision in a fixture is in `source.toml`. A run refuses a
    document where it is not."""
    for name, document in _documents(source):
        try:
            check_declared(source.config, document)
        except ParseError as error:
            raise ContractError(f"{name}: {error}") from error


def check_first_seen(source: RegisteredSource) -> None:
    """A version that we date ourselves (`first_seen`) starts on the day on which the source was
    read, in the source's time zone."""
    zone = source.config.schedule.timezone
    for name, document in _documents(source):
        found = document.expression
        day = day_of(None, found.retrieved_at, source_declared=False, timezone=zone)
        require(
            not found.first_seen or found.valid_from == day,
            f"{name}: a first_seen version starts on {found.valid_from}, and it was read on {day} "
            f"({zone})",
        )


def check_nothing_left_to_do(source: RegisteredSource) -> None:
    """An enabled source has no line in its `source.toml` that the template left to its author: a
    licence, a publisher, how a document is withdrawn."""
    if not source.config.enabled:
        return
    text = (source.path / "source.toml").read_text(encoding="utf-8")
    left = [line.strip() for line in text.splitlines() if re.search(rf"\b{TO_DO}\b", line)]
    msg = f"{source.key} is enabled, and its source.toml still has to be written: "
    require(not left, msg + "; ".join(left))


CHECKS: tuple[Callable[[RegisteredSource], None], ...] = (
    check_routes,
    check_discovery_is_streamed,
    check_fixtures,
    check_golden_replay,
    check_types_are_named,
    check_codes_are_declared,
    check_first_seen,
    check_country,
    check_nothing_left_to_do,
    check_marks,
    check_second_reading,
    check_broken_files,
)
ASYNC_CHECKS: tuple[Callable[[RegisteredSource], Awaitable[None]], ...] = (
    check_offline_collectors_cannot_fetch,
)


async def check_contract(source: RegisteredSource) -> None:
    """Run every check; the first failure raises ContractError."""
    for check in CHECKS:
        check(source)
    for async_check in ASYNC_CHECKS:
        await async_check(source)


def source_dirs(collectors_dir: Path) -> list[Path]:
    """The source packages directly under a directory, by name (not `_template`)."""
    return [
        child
        for child in sorted(collectors_dir.iterdir())
        if child.is_dir()
        and not child.name.startswith(("_", "."))
        and (child / "source.toml").is_file()
    ]


__all__ = [
    "ASYNC_CHECKS",
    "CHECKS",
    "ContractError",
    "check_broken_files",
    "check_codes_are_declared",
    "check_contract",
    "check_country",
    "check_discovery_is_streamed",
    "check_first_seen",
    "check_fixtures",
    "check_golden_replay",
    "check_marks",
    "check_nothing_left_to_do",
    "check_offline_collectors_cannot_fetch",
    "check_routes",
    "check_second_reading",
    "check_types_are_named",
    "source_dirs",
]

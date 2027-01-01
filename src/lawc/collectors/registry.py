"""The registry: every source package, with its validated `source.toml` and collector class.

A source package is a directory with an `__init__.py` that sets `COLLECTOR` to a
`BaseCollector` subclass, a `source.toml` whose `key` is the directory's name, and a
`fixtures/` directory of golden files. `Registry.discover()` finds every such package
under `lawc.collectors`, skipping names that start with `_` (the `_template`). The
scheduler, the CLI and the generic test suite all start from the registry.
"""

import hashlib
import importlib
import importlib.util
import sys
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Self, final

from lawc.collectors.base import (
    BaseCollector,
    CollectorWithoutReader,
    ReadsStoredText,
    SourceHttp,
)
from lawc.collectors.source_config import SourceConfig, SourceConfigError, load_source_config

COLLECTORS_PACKAGE = "lawc.collectors"


class RegistryError(Exception):
    """A source package that cannot be loaded: a missing file, a bad config, no collector."""


class UnknownSourceError(KeyError):
    """No registered source has this key."""


@dataclass(frozen=True, slots=True)
class RegisteredSource:
    """One loaded source package."""

    key: str
    config: SourceConfig
    collector_class: type[BaseCollector]
    path: Path
    module: str

    @property
    def fixtures_dir(self) -> Path:
        """Where the golden fixtures live: `<package>/fixtures/`."""
        return self.path / "fixtures"

    def create(self, http: SourceHttp | None = None) -> BaseCollector:
        """A collector for one run. Without `http` it is offline: any fetch raises."""
        return self.collector_class(self.config, http or SourceHttp.offline())

    @final
    def reader(self) -> ReadsStoredText | None:
        """The source's own collector, offline, when it can read a stored file again. A run that
        wraps the source (`create` then gives another collector) has the same reader."""
        collector = self.collector_class(self.config, SourceHttp.offline())
        return collector if isinstance(collector, ReadsStoredText) else None


def _import_package(path: Path) -> ModuleType:
    """Import the package at `path`: by its dotted name when it is under lawc.collectors,
    otherwise under a private name derived from its path (scaffolds, test copies)."""
    own_dir = Path(__file__).resolve().parent
    if path.parent == own_dir:
        return importlib.import_module(f"{COLLECTORS_PACKAGE}.{path.name}")
    digest = hashlib.sha256(str(path).encode()).hexdigest()[:12]
    name = f"_lawc_source_{path.name}_{digest}"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(
        name, path / "__init__.py", submodule_search_locations=[str(path)]
    )
    if spec is None or spec.loader is None:  # pragma: no cover - a directory always has a spec
        msg = f"{path}: cannot be imported as a package"
        raise RegistryError(msg)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        del sys.modules[name]
        raise
    return module


def load_source_package(path: Path, *, check_key: bool = True) -> RegisteredSource:
    """Load and validate the source package at `path`.

    `check_key=False` skips the rule that `key` equals the directory name; only the
    template needs that, because `lawc new-source` renames it.
    """
    path = path.resolve()
    if not (path / "__init__.py").is_file():
        msg = f"{path}: not a Python package (no __init__.py)"
        raise RegistryError(msg)
    try:
        config = load_source_config(path / "source.toml")
    except SourceConfigError as error:
        raise RegistryError(str(error)) from error
    if check_key and config.key != path.name:
        msg = f"{path}: key {config.key!r} does not match the package name {path.name!r}"
        raise RegistryError(msg)
    module = _import_package(path)
    collector_class = getattr(module, "COLLECTOR", None)
    if collector_class is None:
        msg = f"{path}: __init__.py must set COLLECTOR to the source's collector class"
        raise RegistryError(msg)
    if not (isinstance(collector_class, type) and issubclass(collector_class, BaseCollector)):
        msg = f"{path}: COLLECTOR must be a subclass of BaseCollector, got {collector_class!r}"
        raise RegistryError(msg)
    if issubclass(collector_class, CollectorWithoutReader) and config.is_public:
        msg = (
            f"{path}: {collector_class.__name__} has no reader, so its source cannot publish: "
            "write the reader (BaseCollector.parse), or set collect_only = true in source.toml, "
            "without read_copies"
        )
        raise RegistryError(msg)
    return RegisteredSource(
        key=config.key,
        config=config,
        collector_class=collector_class,
        path=path,
        module=module.__name__,
    )


def _is_source_dir(path: Path) -> bool:
    return (
        path.is_dir()
        and not path.name.startswith(("_", "."))
        and (path / "__init__.py").is_file()
        and (path / "source.toml").is_file()
    )


class Registry:
    """The loaded sources, by key."""

    def __init__(self, sources: Iterable[RegisteredSource]) -> None:
        self._sources: dict[str, RegisteredSource] = {}
        for source in sources:
            if source.key in self._sources:
                msg = f"source {source.key!r} is registered twice"
                raise RegistryError(msg)
            self._sources[source.key] = source

    @classmethod
    def discover(cls, package: str = COLLECTORS_PACKAGE) -> Self:
        """Every source package directly under `package` (default `lawc.collectors`)."""
        module = importlib.import_module(package)
        sources = [
            load_source_package(child)
            for directory in module.__path__
            for child in sorted(Path(directory).iterdir())
            if _is_source_dir(child)
        ]
        return cls(sorted(sources, key=lambda s: s.key))

    @classmethod
    def discover_dir(cls, directory: Path) -> Self:
        """Every source package directly under a directory outside `lawc.collectors`."""
        sources = [
            load_source_package(child)
            for child in sorted(directory.iterdir())
            if _is_source_dir(child)
        ]
        return cls(sources)

    def get(self, key: str) -> RegisteredSource:
        try:
            return self._sources[key]
        except KeyError:
            known = ", ".join(self.keys()) or "none"
            msg = f"no source {key!r} (registered: {known})"
            raise UnknownSourceError(msg) from None

    def keys(self) -> list[str]:
        return list(self._sources)

    def enabled(self) -> list[RegisteredSource]:
        """The sources the worker schedules (`enabled = true` in source.toml)."""
        return [source for source in self._sources.values() if source.config.enabled]

    def public(self) -> Self:
        """The sources that clients may see: not those that only keep daily copies, until these
        are read and published. Use it for every list, filter and count that a client gets
        (docs/collectors.md §6.6)."""
        return type(self)(s for s in self._sources.values() if s.config.is_public)

    def __iter__(self) -> Iterator[RegisteredSource]:
        return iter(self._sources.values())

    def __len__(self) -> int:
        return len(self._sources)

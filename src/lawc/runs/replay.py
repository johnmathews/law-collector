"""The golden replay harness: re-parse stored raw fixtures and compare every field value.

Each source package keeps golden fixtures in `fixtures/`, three files per case:

- `<case>.raw.<ext>`: the bytes exactly as the source served them;
- `<case>.meta.json`: the `DocRef` that found them, `source_url`, `retrieved_at` and
  `media_type`, so `parse` gets the same `RawSnapshot` it would get in a run;
- `<case>.expected.json`: the `NormalizedDocument` that parse must return, as JSON, or
  `{"parse_error": "<text in the message>"}` for a file parse must refuse.

`replay_source` parses each raw file and compares field values, not only the schema
(F24): a wrong date or a lost provision fails the replay even though it validates. A
mismatch names the field path and both values. `update=True` (`lawc replay --update`)
rewrites the expected files from the current parser, deliberately; it leaves expected
parse errors alone.

`parse_guarded` runs `parse` with the network, subprocesses and the clock unavailable,
and the replay also parses each fixture twice: `parse` must be pure.
"""

import contextvars
import datetime as _dt
import difflib
import json
import sys
import time as _time
import types
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, JsonValue, ValidationError

from lawc.collectors.base import (
    BaseCollector,
    DocRef,
    NormalizedDocument,
    ParseError,
    RawSnapshot,
)
from lawc.collectors.marks import read_decided
from lawc.collectors.registry import RegisteredSource

MISSING = "<missing>"
_RAW_MARK = ".raw."
_META = ".meta.json"
_EXPECTED = ".expected.json"


class FixtureError(Exception):
    """The fixtures directory is inconsistent: a raw file without meta, an orphan file."""


class ImpureParseError(Exception):
    """`parse` used the network, a subprocess or the clock."""


# --- fixtures ---------------------------------------------------------------------- #


class FixtureMeta(BaseModel):
    """`<case>.meta.json`: what the run knew when it fetched the raw file."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    ref: DocRef
    source_url: str
    retrieved_at: _dt.datetime
    media_type: str | None = None


@dataclass(frozen=True, slots=True)
class Fixture:
    """One golden case: raw bytes, their metadata, and the expected document."""

    name: str
    raw_path: Path
    meta_path: Path
    expected_path: Path

    def raw_snapshot(self) -> RawSnapshot:
        meta = FixtureMeta.model_validate_json(self.meta_path.read_bytes())
        return RawSnapshot.from_bytes(
            meta.ref,
            self.raw_path.read_bytes(),
            source_url=meta.source_url,
            retrieved_at=meta.retrieved_at,
            media_type=meta.media_type,
        )

    def expected(self) -> JsonValue | None:
        """The expected JSON, or None when the file does not exist yet."""
        if not self.expected_path.exists():
            return None
        value: JsonValue = json.loads(self.expected_path.read_text(encoding="utf-8"))
        return value


def _case_name(path: Path) -> str | None:
    for suffix in (_META, _EXPECTED):
        if path.name.endswith(suffix):
            return path.name.removesuffix(suffix)
    return None


def fixtures_of(source: RegisteredSource) -> list[Fixture]:
    """The source's golden cases, by name. FixtureError if the directory is inconsistent."""
    directory = source.fixtures_dir
    if not directory.is_dir():
        return []
    fixtures: dict[str, Fixture] = {}
    for path in sorted(directory.iterdir()):
        if _RAW_MARK not in path.name:
            continue
        name = path.name.split(_RAW_MARK, 1)[0]
        if name in fixtures:
            msg = f"{directory}: two raw files for case {name!r}"
            raise FixtureError(msg)
        meta = directory / f"{name}{_META}"
        if not meta.is_file():
            msg = f"{directory}: {path.name} has no {meta.name}"
            raise FixtureError(msg)
        fixtures[name] = Fixture(
            name=name,
            raw_path=path,
            meta_path=meta,
            expected_path=directory / f"{name}{_EXPECTED}",
        )
    orphans = sorted(
        path.name
        for path in directory.iterdir()
        if (case := _case_name(path)) is not None and case not in fixtures
    )
    if orphans:
        msg = f"{directory}: files without a raw file: {', '.join(orphans)}"
        raise FixtureError(msg)
    return [fixtures[name] for name in sorted(fixtures)]


# --- comparison ---------------------------------------------------------------------- #


@dataclass(frozen=True, slots=True)
class Mismatch:
    """One field whose value differs. `path` is like `provisions[1].text`."""

    path: str
    expected: Any
    actual: Any

    def describe(self) -> str:
        """One line, or a line diff for long or multi-line text."""
        expected, actual = self.expected, self.actual
        if isinstance(expected, str) and isinstance(actual, str):
            long = max(len(expected), len(actual)) > 80
            if long or "\n" in expected or "\n" in actual:
                diff = difflib.unified_diff(
                    expected.splitlines(),
                    actual.splitlines(),
                    fromfile="expected",
                    tofile="actual",
                    lineterm="",
                    n=1,
                )
                body = "\n".join(f"      {line}" for line in diff)
                return f"{self.path}: text differs\n{body}"
        return f"{self.path}: expected {expected!r}, got {actual!r}"


def _join(path: str, key: str) -> str:
    return f"{path}.{key}" if path else key


def _same_scalar(expected: object, actual: object) -> bool:
    if isinstance(expected, bool) or isinstance(actual, bool):
        return type(expected) is type(actual) and expected == actual
    return expected == actual


def compare(expected: Any, actual: Any, path: str = "") -> list[Mismatch]:
    """Every value-level difference between two JSON values, in document order."""
    if isinstance(expected, dict) and isinstance(actual, dict):
        mismatches: list[Mismatch] = []
        for key in expected:
            if key in actual:
                mismatches += compare(expected[key], actual[key], _join(path, key))
            else:
                mismatches.append(Mismatch(_join(path, key), expected[key], MISSING))
        mismatches += [
            Mismatch(_join(path, key), MISSING, actual[key])
            for key in actual
            if key not in expected
        ]
        return mismatches
    if isinstance(expected, list) and isinstance(actual, list):
        mismatches = []
        if len(expected) != len(actual):
            mismatches.append(Mismatch(path, f"{len(expected)} items", f"{len(actual)} items"))
        for index, (exp, act) in enumerate(zip(expected, actual, strict=False)):
            mismatches += compare(exp, act, f"{path}[{index}]")
        shorter = min(len(expected), len(actual))
        mismatches += [
            Mismatch(f"{path}[{i}]", e, MISSING) for i, e in enumerate(expected) if i >= shorter
        ]
        mismatches += [
            Mismatch(f"{path}[{i}]", MISSING, a) for i, a in enumerate(actual) if i >= shorter
        ]
        return mismatches
    if _same_scalar(expected, actual):
        return []
    return [Mismatch(path or "<document>", expected, actual)]


# --- the purity guard ------------------------------------------------------------- #

_GUARD: contextvars.ContextVar[list[str] | None] = contextvars.ContextVar(
    "lawc_parse_guard", default=None
)
_BANNED_EVENTS = (
    "socket.",
    "subprocess.Popen",
    "os.system",
    "os.exec",
    "os.posix_spawn",
    "os.spawn",
    "os.fork",
    "os.forkpty",
    "sqlite3.connect",
    "urllib.Request",
    "http.client.connect",
)
_hook_installed = False


def _audit(event: str, _args: tuple[object, ...]) -> None:
    violations = _GUARD.get()
    if violations is None or not event.startswith(_BANNED_EVENTS):
        return
    kind = "subprocess" if "Popen" in event or event.startswith("os.") else "network"
    message = f"parse used the {kind} ({event}); parse must be pure"
    violations.append(message)
    raise ImpureParseError(message)


def _install_hook() -> None:
    global _hook_installed
    if not _hook_installed:
        sys.addaudithook(_audit)
        _hook_installed = True


def _clock_used(name: str) -> Callable[..., Any]:
    def refuse(*_args: object, **_kwargs: object) -> Any:
        message = f"parse used the clock ({name}); parse must be pure"
        violations = _GUARD.get()
        if violations is not None:
            violations.append(message)
        raise ImpureParseError(message)

    return refuse


class _GuardedDatetime(_dt.datetime):
    now = classmethod(_clock_used("datetime.now"))
    utcnow = classmethod(_clock_used("datetime.utcnow"))
    today = classmethod(_clock_used("datetime.today"))


class _GuardedDate(_dt.date):
    today = classmethod(_clock_used("date.today"))


_CLOCK_FUNCTIONS = (
    "time",
    "time_ns",
    "monotonic",
    "monotonic_ns",
    "perf_counter",
    "perf_counter_ns",
    "sleep",
)


def _guarded_module(module: types.ModuleType) -> types.ModuleType:
    proxy = types.ModuleType(module.__name__)
    proxy.__dict__.update(module.__dict__)
    if module is _dt:
        proxy.__dict__.update(datetime=_GuardedDatetime, date=_GuardedDate)
    else:
        proxy.__dict__.update({name: _clock_used(f"time.{name}") for name in _CLOCK_FUNCTIONS})
    return proxy


def _replacement(value: object) -> object | None:
    """The guarded stand-in for a clock reference held in a module's globals, if any."""
    if value is _dt.datetime:
        return _GuardedDatetime
    if value is _dt.date:
        return _GuardedDate
    if value is _dt or value is _time:
        return _guarded_module(value)
    for name in _CLOCK_FUNCTIONS:
        if value is getattr(_time, name):
            return _clock_used(f"time.{name}")
    return None


def _collector_modules(collector: BaseCollector) -> list[types.ModuleType]:
    """The modules that define the collector's classes, and their sibling modules."""
    names: set[str] = set()
    for cls in type(collector).__mro__:
        module = cls.__module__
        if module.startswith(("lawc.collectors.base", "builtins", "abc")):
            continue
        names.add(module)
        package = module.rpartition(".")[0]
        names |= {n for n in sys.modules if package and n.startswith(f"{package}.")}
    return [sys.modules[name] for name in sorted(names) if name in sys.modules]


@contextmanager
def _clock_hidden(collector: BaseCollector) -> Iterator[None]:
    patched: list[tuple[types.ModuleType, str, object]] = []
    try:
        for module in _collector_modules(collector):
            for name, value in list(vars(module).items()):
                stand_in = _replacement(value)
                if stand_in is not None:
                    patched.append((module, name, value))
                    setattr(module, name, stand_in)
        yield
    finally:
        for module, name, value in reversed(patched):
            setattr(module, name, value)


def parse_guarded(collector: BaseCollector, raw: RawSnapshot) -> NormalizedDocument:
    """`collector.parse(raw)` with the network, subprocesses and the clock unavailable, once the
    source's list of marks lets the file through, as in a run.

    Raises ImpureParseError if parse reached for any of them, even if it caught the
    error itself. The clock is hidden by swapping `datetime`, `date` and `time` in the
    collector's own modules for the duration of the call, so logging still works.
    """
    _install_hook()
    violations: list[str] = []
    token = _GUARD.set(violations)
    try:
        with _clock_hidden(collector):
            document = read_decided(collector.checks, raw.body, lambda: collector.parse(raw))
    finally:
        _GUARD.reset(token)
    if violations:
        raise ImpureParseError(violations[0])
    return document


# --- replay -------------------------------------------------------------------------- #


@dataclass(slots=True)
class CaseResult:
    """The outcome of one fixture: mismatches, or an error that stopped the comparison."""

    source_key: str
    fixture: Fixture
    mismatches: list[Mismatch] = field(default_factory=list)
    error: str | None = None
    updated: bool = False

    @property
    def ok(self) -> bool:
        return self.error is None and not self.mismatches


def _dump(document: NormalizedDocument) -> JsonValue:
    dumped: JsonValue = document.model_dump(mode="json")
    return dumped


def _write_expected(fixture: Fixture, value: JsonValue) -> None:
    text = json.dumps(value, indent=2, ensure_ascii=False) + "\n"
    fixture.expected_path.write_text(text, encoding="utf-8")


def _expected_parse_error(expected: JsonValue | None) -> str | None:
    if isinstance(expected, dict) and set(expected) == {"parse_error"}:
        return str(expected["parse_error"])
    return None


def replay_fixture(
    source: RegisteredSource, collector: BaseCollector, fixture: Fixture, *, update: bool = False
) -> CaseResult:
    """Parse one fixture (guarded, and twice) and compare it with its expected file."""
    result = CaseResult(source_key=source.key, fixture=fixture)
    expected = fixture.expected()
    wanted_error = _expected_parse_error(expected)
    try:
        document = parse_guarded(collector, fixture.raw_snapshot())
    except ParseError as error:
        if wanted_error is not None and wanted_error in str(error):
            return result
        result.error = f"parse raised ParseError: {error}"
        return result
    except (ImpureParseError, ValidationError, Exception) as error:
        result.error = f"parse raised {type(error).__name__}: {error}"
        return result
    if wanted_error is not None:
        result.error = f"expected a ParseError containing {wanted_error!r}, but parse succeeded"
        return result

    again = collector.parse(fixture.raw_snapshot())
    if again != document:
        differences = compare(_dump(document), _dump(again))
        result.error = "parse is not deterministic: two parses of the same bytes differ at " + (
            ", ".join(m.path for m in differences) or "an unknown field"
        )
        return result

    declared = document.expression.schema_version
    sniffed = collector.declared_schema_version(fixture.raw_snapshot())
    if sniffed is not None and sniffed != declared:
        result.error = (
            f"declared_schema_version says {sniffed!r} but parse gives schema_version "
            f"{declared!r}; they must agree"
        )
        return result
    if declared is not None and declared not in source.config.schema_versions:
        result.error = (
            f"the document declares schema version {declared!r}, which source.toml "
            f"does not list in schema_versions {list(source.config.schema_versions)}"
        )
        return result

    actual = _dump(document)
    if update:
        if expected != actual:
            _write_expected(fixture, actual)
            result.updated = True
        return result
    if expected is None:
        result.error = (
            f"no expected file ({fixture.expected_path.name}); "
            f"run `lawc replay {source.key} --update` and review the result"
        )
        return result
    result.mismatches = compare(expected, actual)
    return result


def replay_source(
    source: RegisteredSource, *, update: bool = False, cases: set[str] | None = None
) -> list[CaseResult]:
    """Replay every fixture of a source (or the named `cases`) with an offline collector."""
    collector = source.create()
    return [
        replay_fixture(source, collector, fixture, update=update)
        for fixture in fixtures_of(source)
        if cases is None or fixture.name in cases
    ]


def format_report(results: list[CaseResult]) -> str:
    """A readable report: one line per fixture, each mismatch or error indented below it."""
    lines: list[str] = []
    for result in results:
        status = "UPDATED" if result.updated else ("ok" if result.ok else "FAIL")
        lines.append(f"{status:7} {result.source_key}/{result.fixture.name}")
        if result.error is not None:
            lines.append(f"    {result.error}")
        lines += [f"    {mismatch.describe()}" for mismatch in result.mismatches]
    passed = sum(result.ok for result in results)
    lines.append(f"{passed}/{len(results)} fixtures match")
    return "\n".join(lines)

"""The workspace: the agent's copy of the code, its diff against the bundle, and replay.

- `prepare` copies /bundle/repo to /workspace/repo (an in-memory filesystem), which the
  agent edits.
- `add_fixture` copies a failing file of the bundle into a new golden fixture. The file
  tools cannot: they show no byte order mark and change line ends.
- `make_diff` compares the two copies and returns a unified diff of changed text files.
- `run_replay` runs `lawc replay <source>` on a fresh tree: the bundle's code with only the
  workspace's copy of the source's package laid over it, so an edit to the replay harness
  or to law-collector itself cannot make a fixture pass.
"""

import asyncio
import difflib
import json
import os
import re
import shutil
import tempfile
from pathlib import Path

BUNDLE = Path("/bundle")
BUNDLE_REPO = BUNDLE / "repo"
WORK_REPO = Path("/workspace/repo")
LAWC_PYTHON = os.environ.get("LAWC_PYTHON", "/opt/lawc/bin/python")
REPLAY_TIMEOUT = 300.0
MAX_OUTPUT = 50_000
MAX_DIFF = 512 * 1024
"""Bytes: the host takes no larger diff (`lawc.healer.tools.MAX_DIFF_BYTES`)."""
ROOM = 100 * 1024
"""Kept free in it for the expected file (86 kB for a law of 462 kB) and the code."""
CASE = re.compile(r"[A-Za-z0-9_-]{1,80}")
SKIP_DIRS = frozenset({"__pycache__", ".git", ".mypy_cache", ".pytest_cache", ".ruff_cache"})


class PatchError(ValueError):
    """The workspace holds a change that cannot be part of a patch."""


def source_dir(source_key: str) -> str:
    return f"src/lawc/collectors/{source_key}"


def prepare(bundle_repo: Path = BUNDLE_REPO, work_repo: Path = WORK_REPO) -> Path:
    if work_repo.exists():
        shutil.rmtree(work_repo)
    shutil.copytree(bundle_repo, work_repo, symlinks=True)
    return work_repo


def add_fixture(
    source_key: str, file: str, case: str, bundle: Path = BUNDLE, work_repo: Path = WORK_REPO
) -> str:
    """Copy a file of evidence/failing/, byte for byte, to `<case>.raw.<ext>` of the source's
    fixtures, with a `.meta.json` of what the bundle knows. Returns what is left to do."""
    evidence = json.loads((bundle / "incident.json").read_text("utf-8"))["evidence"]
    failing = {
        Path(entry["path"]).name: entry
        for entry in evidence
        if entry.get("role") == "failing" and "path" in entry
    }
    entry = failing.get(file.removeprefix("/bundle/").removeprefix("evidence/failing/"))
    if entry is None:
        raise PatchError(f"no such failing file; there are: {', '.join(failing) or 'none'}")
    if not CASE.fullmatch(case):
        raise PatchError("a case name is 1 to 80 letters, digits, '_' and '-'")
    data = (bundle / entry["path"]).read_bytes()
    folder = work_repo / source_dir(source_key) / "fixtures"
    if any(folder.glob(f"{case}.*")):
        raise PatchError(f"the case {case} exists; choose another name")
    folder.mkdir(parents=True, exist_ok=True)
    meta = json.dumps(entry.get("fixture_meta") or {}, indent=2, ensure_ascii=False)
    raw = folder / f"{case}.raw{Path(entry['path']).suffix}"
    raw.write_bytes(data)
    (folder / f"{case}.meta.json").write_text(meta + "\n", encoding="utf-8")
    try:
        _lines(raw, "the file")  # refuses what is not text
        if len(make_diff(source_key, bundle / "repo", work_repo).encode()) + ROOM > MAX_DIFF:
            raise PatchError("the file is too large, with what the patch holds already")
    except PatchError as error:
        remove_fixture(source_key, case, bundle, work_repo)
        raise PatchError(
            f"{error}. If this file cannot be in the patch, propose it without this fixture "
            "and say so in the report: a person adds it"
        ) from error
    return (
        f"Added {case}.raw{Path(entry['path']).suffix} and {case}.meta.json in {folder}. Do not "
        f"change the raw file. Write {case}.expected.json. The meta file is what the run knew: "
        "change it only when `ref` lacks what the other fixtures have (a run of an older "
        "release). The host checks that the old code fails on it for the reason in the run."
    )


def remove_fixture(
    source_key: str, case: str, bundle: Path = BUNDLE, work_repo: Path = WORK_REPO
) -> str:
    """Take back a fixture that the agent added; never one that the bundle has."""
    if not CASE.fullmatch(case):
        raise PatchError("a case name is 1 to 80 letters, digits, '_' and '-'")
    fixtures = f"{source_dir(source_key)}/fixtures"
    if any((bundle / "repo" / fixtures).glob(f"{case}.*")):
        raise PatchError(f"{case} is in the bundle; only a fixture that you added can go")
    added = sorted((work_repo / fixtures).glob(f"{case}.*"))
    if not added:
        raise PatchError(f"there is no fixture {case}")
    for path in added:
        path.unlink()
    return f"Removed {', '.join(path.name for path in added)}."


def _files(root: Path) -> set[str]:
    found: set[str] = set()
    if not root.exists():
        return found
    for directory, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in SKIP_DIRS]
        for name in filenames:
            if name.endswith((".pyc", ".pyo")):
                continue
            found.add(Path(directory, name).relative_to(root).as_posix())
        for name in dirnames:
            path = Path(directory, name)
            if path.is_symlink():
                found.add(path.relative_to(root).as_posix())
    return found


def _lines(path: Path, relative: str) -> list[str] | None:
    """A file's lines, None if it does not exist. Refuses symlinks and binary files."""
    if path.is_symlink():
        raise PatchError(f"{relative} is a symbolic link; links cannot be part of a patch")
    if not path.exists():
        return None
    data = path.read_bytes()
    if b"\x00" in data:
        raise PatchError(f"{relative} is a binary file; binary files cannot be part of a patch")
    try:
        # Not splitlines(): it splits on "\r", "\f" and more, and a diff has only "\n".
        return re.findall(r"[^\n]*\n|[^\n]+$", data.decode("utf-8"))
    except UnicodeDecodeError as error:
        raise PatchError(f"{relative} is not UTF-8 text") from error


def make_diff(source_key: str, base: Path = BUNDLE_REPO, work: Path = WORK_REPO) -> str:
    """A unified diff from the bundle's code to the workspace's, inside the source only."""
    scope = source_dir(source_key) + "/"
    changed_outside: list[str] = []
    parts: list[str] = []
    for relative in sorted(_files(base) | _files(work)):
        old_path, new_path = base / relative, work / relative
        if (
            not old_path.is_symlink()
            and not new_path.is_symlink()
            and old_path.is_file()
            and new_path.is_file()
            and old_path.read_bytes() == new_path.read_bytes()
        ):
            continue
        if (
            old_path.is_symlink()
            and new_path.is_symlink()
            and os.readlink(old_path) == os.readlink(new_path)
        ):
            continue
        if not relative.startswith(scope):
            changed_outside.append(relative)
            continue
        old = _lines(old_path, relative)
        new = _lines(new_path, relative)
        for line in difflib.unified_diff(
            old or [],
            new or [],
            fromfile=f"a/{relative}" if old is not None else "/dev/null",
            tofile=f"b/{relative}" if new is not None else "/dev/null",
        ):
            parts.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    if changed_outside:
        listed = ", ".join(changed_outside[:10])
        raise PatchError(
            f"files outside {scope} were changed ({listed}); a patch may change only the "
            "source's package, so undo those changes first"
        )
    return "".join(parts)


async def run_replay(
    source_key: str,
    case: str | None = None,
    *,
    base: Path = BUNDLE_REPO,
    work: Path = WORK_REPO,
    python: str = LAWC_PYTHON,
    timeout: float = REPLAY_TIMEOUT,
) -> str:
    """`lawc replay` on the bundle's code with the workspace's source package over it."""
    with tempfile.TemporaryDirectory(prefix="replay-") as tree:
        src = Path(tree, "src")
        shutil.copytree(base / "src", src, symlinks=True)
        package = Path(tree, source_dir(source_key))
        shutil.rmtree(package, ignore_errors=True)
        if (work / source_dir(source_key)).is_dir():
            shutil.copytree(work / source_dir(source_key), package, symlinks=True)
        command = [python, "-m", "lawc", "replay", source_key]
        if case:
            command += ["--case", case]
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            cwd=tree,
            env={
                "PATH": "/usr/local/bin:/usr/bin:/bin",
                "PYTHONPATH": str(src),
                "PYTHONDONTWRITEBYTECODE": "1",
                "HOME": os.environ.get("HOME", "/home/agent"),
            },
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(), timeout)
        except TimeoutError:
            process.kill()
            await process.wait()
            return f"lawc replay {source_key}: stopped after {timeout:g} s"
    text = output.decode("utf-8", errors="replace")
    if len(text) > MAX_OUTPUT:
        text = text[:MAX_OUTPUT] + f"\n[output cut at {MAX_OUTPUT} characters]"
    meaning = {0: "every fixture passed", 1: "some fixtures failed", 2: "replay could not run"}
    summary = meaning.get(process.returncode or 0, "replay failed")
    return f"lawc replay {source_key}: exit {process.returncode} ({summary})\n{text}"

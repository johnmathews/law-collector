"""The workspace: the agent's copy of the code, its diff against the bundle, and replay.

- `prepare` copies /bundle/repo to /workspace/repo (an in-memory filesystem), which the
  agent edits.
- `make_diff` compares the two copies and returns a unified diff of changed text files.
- `run_replay` runs `lawc replay <source>` on a fresh tree: the bundle's code with only the
  workspace's copy of the source's package laid over it, so an edit to the replay harness
  or to law-collector itself cannot make a fixture pass.
"""

import asyncio
import difflib
import os
import shutil
import tempfile
from pathlib import Path

BUNDLE_REPO = Path("/bundle/repo")
WORK_REPO = Path("/workspace/repo")
LAWC_PYTHON = os.environ.get("LAWC_PYTHON", "/opt/lawc/bin/python")
REPLAY_TIMEOUT = 300.0
MAX_OUTPUT = 50_000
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
        return data.decode("utf-8").splitlines(keepends=True)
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

"""Tests for scripts/move_latest.py and the two workflows around it (ADR-0023).

Moving `latest` deploys to production, so these pin when it may move: in release.yml only
while AUTO_DEPLOY is `true`, and in the script only when all three images have the build.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]  # pyyaml: in the dev group through zensical

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "scripts" / "move_latest.py"
WORKFLOWS = REPO_ROOT / ".github" / "workflows"

OLD = "a" * 40
NEW = "b" * 40
BRANCH = "c" * 40  # built, but not on main


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("move_latest", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["move_latest"] = module
    spec.loader.exec_module(module)
    return module


move_latest = _load()


class Registry:
    """A stand-in for `docker buildx imagetools`: each tag names the commit of its build."""

    def __init__(self) -> None:
        self.tags: dict[str, str] = {}
        self.moved: list[str] = []
        for image in move_latest.IMAGES:
            for commit in (OLD, NEW, BRANCH):
                self.tags[f"{image}:sha-{commit[:7]}"] = commit
            self.tags[f"{image}:latest"] = OLD
            self.tags[f"{image}:main"] = NEW

    def __call__(self, command: str, *args: str) -> str:
        if command == "create":
            _, target, source = args
            assert "@sha256:" in source  # the digest that was checked, never a tag
            self.tags[target] = self._commit(source)
            self.moved.append(target)
            return ""
        ref, _, template = args
        commit = self._commit(ref)
        if template == "{{json .Manifest}}":
            return json.dumps({"digest": f"sha256:{ref.rpartition(':')[0]}-{commit}"})
        labels = {move_latest.REVISION: commit} if commit else None
        return json.dumps({"linux/amd64": {"config": {"Labels": labels}}})

    def _commit(self, ref: str) -> str:
        _, at, build = ref.partition("@")
        if at:
            return build.rpartition("-")[2]
        if ref not in self.tags:
            raise move_latest.DeployError(f"{ref}: not found")
        return self.tags[ref]


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> Registry:
    fake = Registry()
    monkeypatch.setattr(move_latest, "_imagetools", fake)
    monkeypatch.setattr(move_latest, "_git", _git_with_old_and_new_on_main)
    return fake


def _git_with_old_and_new_on_main(command: str, *args: str) -> subprocess.CompletedProcess[str]:
    if command == "rev-parse":
        sha = args[-1].removesuffix("^{commit}")
        full = next((c for c in (OLD, NEW, BRANCH) if c.startswith(sha)), "")
        return subprocess.CompletedProcess([], 0 if full else 1, f"{full}\n", "")
    assert (command, args[0], args[2]) == ("merge-base", "--is-ancestor", "origin/main")
    return subprocess.CompletedProcess([], 0 if args[1] in (OLD, NEW) else 1, "", "")


def test_the_newest_build_goes_out_with_the_app_last(
    registry: Registry, capsys: pytest.CaptureFixture[str]
) -> None:
    assert move_latest.main([]) == 0
    assert registry.moved == [f"{image}:latest" for image in move_latest.IMAGES]
    assert registry.moved[-1] == "ghcr.io/johnmathews/law-collector:latest"
    assert all(registry.tags[tag] == NEW for tag in registry.moved)
    out = capsys.readouterr().out
    assert "moved from aaaaaaa to bbbbbbb" in out
    assert "compare/aaaaaaa...bbbbbbb" in out


@pytest.mark.parametrize("sha", [OLD, OLD[:7], f" {OLD[:12].upper()} "])
def test_a_named_commit_goes_out_instead_of_the_newest(registry: Registry, sha: str) -> None:
    registry.tags[f"{move_latest.APP}:latest"] = NEW
    assert move_latest.main(["--sha", sha]) == 0
    assert all(registry.tags[f"{image}:latest"] == OLD for image in move_latest.IMAGES)


@pytest.mark.parametrize("image", move_latest.IMAGES)
def test_nothing_moves_while_one_image_lacks_the_build(
    registry: Registry, image: str, capsys: pytest.CaptureFixture[str]
) -> None:
    del registry.tags[f"{image}:sha-{NEW[:7]}"]
    assert move_latest.main([]) == 1
    assert registry.moved == []
    assert f"no usable build of bbbbbbb for {image}," in capsys.readouterr().err


@pytest.mark.parametrize("sha", ["main", "abc", "b" * 41, "bbbbbbb; id", "--help-me"])
def test_what_is_not_a_commit_is_refused(registry: Registry, sha: str) -> None:
    assert move_latest.main([f"--sha={sha}"]) == 1
    assert registry.moved == []


@pytest.mark.parametrize("sha", [BRANCH, BRANCH[:7], "d" * 40])
def test_a_commit_that_is_not_on_main_is_refused(
    registry: Registry, sha: str, capsys: pytest.CaptureFixture[str]
) -> None:
    assert move_latest.main(["--sha", sha]) == 1
    assert registry.moved == []
    assert "not one commit on main" in capsys.readouterr().err


@pytest.mark.parametrize("image", move_latest.IMAGES)
def test_a_tag_that_holds_another_commits_build_is_refused(registry: Registry, image: str) -> None:
    registry.tags[f"{image}:sha-{NEW[:7]}"] = BRANCH
    assert move_latest.main([]) == 1
    assert registry.moved == []


def test_an_image_without_its_commit_is_refused(registry: Registry) -> None:
    registry.tags[f"{move_latest.APP}:main"] = ""
    assert move_latest.main([]) == 1
    assert registry.moved == []


def test_a_dry_run_moves_nothing(registry: Registry, capsys: pytest.CaptureFixture[str]) -> None:
    assert move_latest.main(["--dry-run"]) == 0
    assert registry.moved == []
    assert "would move" in capsys.readouterr().out


def test_the_build_already_out_is_reported_as_such(
    registry: Registry, capsys: pytest.CaptureFixture[str]
) -> None:
    assert move_latest.main(["--sha", OLD]) == 0
    assert "already aaaaaaa" in capsys.readouterr().out


def _workflow(name: str) -> dict[Any, Any]:
    loaded: dict[Any, Any] = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    return loaded


def _metadata_steps(workflow: dict[Any, Any]) -> list[dict[str, Any]]:
    return [
        step["with"]
        for job in workflow["jobs"].values()
        for step in job["steps"]
        if step.get("uses", "").startswith("docker/metadata-action@")
    ]


def test_a_merge_moves_latest_only_while_auto_deploy_is_true() -> None:
    steps = _metadata_steps(_workflow("release.yml"))
    assert len(steps) == 2  # the app, and the matrix of the repair agent's two images
    for step in steps:
        assert step["flavor"] == "latest=false"
        tags = step["tags"].splitlines()
        assert [tag for tag in tags if "latest" in tag] == [
            "type=raw,value=latest,enable="
            "${{ vars.AUTO_DEPLOY == 'true' && github.ref == 'refs/heads/main' }}"
        ]
        assert "type=raw,value=main,enable={{is_default_branch}}" in tags
        assert "type=sha,format=short,prefix=sha-" in tags


def test_release_publishes_every_image_the_script_moves() -> None:
    release = _workflow("release.yml")
    matrix = release["jobs"]["publish-agent-images"]["strategy"]["matrix"]["include"]
    published = {release["env"]["IMAGE"], *(entry["image"] for entry in matrix)}
    assert published == set(move_latest.IMAGES)


def test_deploy_runs_only_on_request_and_only_from_main() -> None:
    deploy = _workflow("deploy.yml")
    # YAML 1.1 reads the key `on` as true.
    triggers = deploy[True]
    assert list(triggers) == ["workflow_dispatch"]
    job = deploy["jobs"]["move-latest"]
    assert job["if"] == "github.ref == 'refs/heads/main'"
    assert job["steps"][0]["with"]["fetch-depth"] == 0  # the script reads main's history
    step = job["steps"][-1]
    # The input reaches the shell as a variable, never as text in the script.
    assert step["env"] == {"SHA": "${{ inputs.sha }}"}
    assert "${{" not in step["run"]
    assert step["shell"] == "bash"

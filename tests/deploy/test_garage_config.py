"""deploy/garage/garage.toml keeps the promises of docs/operations.md section 10 (W30).

On the home server Garage's blocks live on an NFS share, mounted over the `garage-data` volume's
directory on the host; its metadata stays on the VM's disk. The home server's role finds that
directory from the Compose project and volume names, so renaming either would put Garage on an
empty local volume. A rename also needs the home server's mount moved first.
"""

import tomllib
from pathlib import Path
from typing import Any

import yaml  # type: ignore[import-untyped]  # pyyaml: in the dev group through zensical

REPO = Path(__file__).resolve().parents[2]
GARAGE_TOML = REPO / "deploy" / "garage" / "garage.toml"
COMPOSE = REPO / "deploy" / "compose.prod.yml"


def _garage() -> dict[str, Any]:
    with GARAGE_TOML.open("rb") as handle:
        return tomllib.load(handle)


def _compose() -> dict[str, Any]:
    loaded: dict[str, Any] = yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))
    return loaded


def test_a_put_succeeds_only_once_its_blocks_are_synced() -> None:
    # Without it, a full NFS share took a PUT whose blocks were left truncated (W30).
    assert _garage()["data_fsync"] is True


def test_the_blocks_and_the_metadata_are_on_separate_named_volumes() -> None:
    garage = _garage()
    volumes = _compose()["services"]["garage"]["volumes"]
    assert f"garage-data:{garage['data_dir']}" in volumes
    assert f"garage-meta:{garage['metadata_dir']}" in volumes
    assert garage["data_dir"] != garage["metadata_dir"]
    assert not garage["data_dir"].startswith(garage["metadata_dir"] + "/")
    assert not garage["metadata_dir"].startswith(garage["data_dir"] + "/")


def test_the_volume_the_home_server_mounts_the_share_over_keeps_its_name() -> None:
    compose = _compose()
    assert compose["name"] == "law-collector-prod"
    assert "garage-data" in compose["volumes"]
    # A driver or driver options would move the blocks somewhere the home server's mount is not.
    assert not compose["volumes"]["garage-data"]

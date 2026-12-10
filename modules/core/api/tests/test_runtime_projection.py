"""Synthetic host assembly; these tests never launch a collector or use Storage."""

from __future__ import annotations

import json
import stat
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from ear_adapter.native_worker_cli import Settings as WorkerSettings
from ear_adapter.native_worker_cli import _enabled
from ear_api.account_module_controls import AccountModuleControls, ModulePreference
from ear_api.module_manifests import discover_installed_modules
from ear_api.private_settings import PrivateSettingsFile
from ear_api.runtime_projection import RuntimeLane, main
from ear_contracts.module_policy import policy_enabled

RECORDING = "recording_upload"
LEGACY = "legacy_ear"
COLLECT = "collect_librechat"


def private(path: Path) -> Path:
    path.mkdir(mode=0o700)
    return path


def write(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(json.dumps(payload))
    path.chmod(0o600)


def provision(base: Path, subject: str, root: Path) -> Path:
    lane = private(base / subject)
    private(lane / "worker-policy")
    config = lane / "runtime.json"
    write(
        config,
        {
            "policy_root": str(root),
            "subject": subject,
            "collector_commands": {
                LEGACY: [f"/trusted/{subject}-once", "--fixed"],
                COLLECT: [f"/trusted/{subject}-collect"],
            },
        },
    )
    return config


@pytest.fixture
def lanes(tmp_path: Path):
    root = private(tmp_path / "controls")
    paths = [provision(tmp_path, name, root) for name in ("a", "b")]
    catalog = discover_installed_modules()
    a, b = (AccountModuleControls(root, name, catalog) for name in ("a", "b"))
    return root, paths, a, b


def set_policy(controls, module: str, enabled: bool, revision: int = 1, *, admin: bool = False):
    controls.update(
        module,
        ModulePreference(enabled=enabled, expected_revision=revision),
        operator=admin,
    )


def target(config: Path) -> Path:
    return config.parent / "worker-policy" / "module-center-state.json"


def native_enabled(state: Path) -> bool:
    # Use the unchanged native CLI's exact policy gate, without opening a spool.
    return _enabled(
        WorkerSettings(
            spool_root=state.parent / "unused-spool",
            scratch_dir=state.parent / "unused-scratch",
            version="synthetic",
            command=("/unused",),
            ffmpeg="/unused",
            ffprobe="/unused",
            storage_url="http://127.0.0.1:1",
            storage_token="unused",
            module_state_dir=state.parent,
        )
    )


def test_projects_exact_v3_for_separate_native_workers(lanes, capsys):
    _, (pa, pb), a, b = lanes
    sa, sb = target(pa), target(pb)
    set_policy(a, RECORDING, True)
    set_policy(b, "location_upload", True)
    assert main(["--config", str(pa)]) == 0
    assert main(["--config", str(pb)]) == 0
    assert capsys.readouterr().out.splitlines() == ['{"status": "projected"}'] * 2
    assert stat.S_IMODE(sa.stat().st_mode) == stat.S_IMODE(sb.stat().st_mode) == 0o600
    assert json.loads(sa.read_bytes()) == {
        "version": 3,
        "results_enabled": True,
        "results_revision": 1,
        "legacy_ear_enabled": False,
        "legacy_ear_revision": 1,
        "recording_upload_enabled": True,
        "recording_upload_revision": 2,
        "location_upload_enabled": False,
        "location_upload_revision": 1,
        "librechat": {"enabled": False, "revision": 1, "trigger": "idle"},
    }
    assert native_enabled(sa)
    assert not native_enabled(sb)
    assert policy_enabled(sb.parent, "location_upload")
    set_policy(b, RECORDING, True)
    assert RuntimeLane.load(pb).project() == "projected"
    assert native_enabled(sb)
    set_policy(a, RECORDING, False, admin=True)
    with sa.open("rb") as old:
        assert RuntimeLane.load(pa).project() == "projected"
        assert RuntimeLane.load(pb).project() == "projected"
        assert json.load(old)["recording_upload_enabled"] is True  # atomic replacement
    assert not native_enabled(sa)
    assert not native_enabled(sb)
    set_policy(a, RECORDING, True, 2, admin=True)
    set_policy(a, RECORDING, False, 2)
    assert RuntimeLane.load(pa).project() == "projected"
    assert RuntimeLane.load(pb).project() == "projected"
    assert not native_enabled(sa)
    assert native_enabled(sb)


@pytest.mark.parametrize("broken", ["json", "symlink", "permissions", "missing-root", "not-dir"])
def test_source_failure_replaces_stale_enabled_policy(lanes, broken: str):
    root, (pa, pb), a, b = lanes
    set_policy(a, RECORDING, True)
    set_policy(b, RECORDING, True)
    lane = RuntimeLane.load(pa)
    assert lane.project() == RuntimeLane.load(pb).project() == "projected"
    path = root / "account-a.json"
    if broken == "json":
        path.write_text('{"do not echo":')
    elif broken == "symlink":
        path.unlink()
        path.symlink_to(root / "account-b.json")
    elif broken == "permissions":
        root.chmod(0o755)
    else:
        root.rename(root.with_name("withdrawn"))
        if broken == "not-dir":
            root.touch()
    assert lane.project() == "unavailable"
    assert not native_enabled(target(pa))
    assert not policy_enabled(target(pa).parent, "location_upload")
    assert not json.loads(target(pa).read_bytes())["librechat"]["enabled"]
    assert native_enabled(target(pb))  # no cross-lane write
    assert main(["--config", str(pa)]) == 1


def test_write_failure_withdraws_old_policy(lanes, monkeypatch):
    _, (pa, _), a, _ = lanes
    lane = RuntimeLane.load(pa)
    set_policy(a, RECORDING, True)
    assert lane.project() == "projected"
    set_policy(a, RECORDING, False, 2)
    monkeypatch.setattr(PrivateSettingsFile, "write", Mock(side_effect=OSError))
    assert main(["--config", str(pa)]) == 1
    with pytest.raises(FileNotFoundError):
        native_enabled(target(pa))


def test_bad_lane_or_target_cannot_redirect_projection(lanes):
    root, (pa, pb), a, b = lanes
    set_policy(a, RECORDING, True)
    set_policy(b, "location_upload", True)
    assert main(["--config", str(pa)]) == 0
    assert main(["--config", str(pb)]) == 0
    baseline = target(pb).read_bytes()
    path = target(pa)
    path.unlink()
    path.parent.rmdir()
    path.parent.symlink_to(target(pb).parent, target_is_directory=True)
    assert main(["--config", str(pa)]) == 1
    assert target(pb).read_bytes() == baseline
    path.parent.unlink()
    private(path.parent)
    write(pa, {"subject": "b", "policy_root": str(root)})
    assert main(["--config", str(pa)]) == 1
    write(pa, {"subject": "a", "policy_root": str(path.parent)})
    assert main(["--config", str(pa)]) == 1
    assert not path.exists()
    write(pa, {"subject": "a", "policy_root": str(root), "target": str(target(pb))})
    assert main(["--config", str(pa)]) == 1
    write(pa, {"subject": "a", "policy_root": str(root)})
    pa.chmod(0o644)
    assert main(["--config", str(pa)]) == 1
    assert target(pb).read_bytes() == baseline


def test_target_symlink_is_replaced_not_followed(lanes):
    _, (pa, pb), a, _ = lanes
    set_policy(a, RECORDING, True)
    assert RuntimeLane.load(pb).project() == "projected"
    baseline = target(pb).read_bytes()
    target(pa).symlink_to(target(pb))
    assert RuntimeLane.load(pa).project() == "projected"
    assert not target(pa).is_symlink()
    assert native_enabled(target(pa))
    assert target(pb).read_bytes() == baseline

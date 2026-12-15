"""Build-only checks; these don't launch a restricted instance or use a private SDK."""

import base64
import csv
import hashlib
import json
import os
import runpy
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from ear_api.module_manifests import discover_installed_modules, discover_internal_modules

from tools.build_earmod import build as reader

ROOT = Path(__file__).resolve().parents[1]
NATIVE = ROOT / "deploy/portable/native"
BUILD = runpy.run_path(str(NATIVE / "build.py"))


@pytest.mark.parametrize(
    "profile",
    [{}, {"restricted": True, "core_only": True}, {"restricted": True, "recording_only": True}],
)
def test_reader_requires_restricted_stock_before_build_or_export(tmp_path, monkeypatch, profile):
    monkeypatch.setitem(sys.modules, "build", SimpleNamespace(**BUILD))
    release = runpy.run_path(str(NATIVE / "release.py"))["release"]
    with pytest.raises(ValueError, match="--separate-reader requires --restricted stock"):
        BUILD["build"](None, tmp_path, separate_reader=True, **profile)
    with pytest.raises(ValueError, match="--separate-reader requires --restricted stock"):
        release("HEAD", None, None, None, tmp_path, tmp_path, separate_reader=True, **profile)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("separate", [True, False])
def test_restricted_stock_selection_and_host_only_manager(tmp_path, monkeypatch, separate):
    build = BUILD["build"]
    monkeypatch.setitem(build.__globals__, "unpack_python", Mock())
    for module, function in [
        ("build_postgres", "build_postgres"),
        ("build_nats", "install_nats"),
        ("build_bwrap", "build_bwrap"),
        ("build_restricted", "install_restricted"),
    ]:
        monkeypatch.setitem(sys.modules, module, SimpleNamespace(**{function: Mock()}))
    monkeypatch.setattr(sys.modules["build_bwrap"], "install_worker", Mock(), raising=False)
    calls = []

    def run(cmd, *, env=None, **kwargs):
        calls.append(cmd)
        if cmd[0] == "uv":
            assert env is not None
            assert cmd[3:7] == ["--package", "ear-api", "--extra", "stock"]
            assert ("ear-sequential-records" in cmd) == separate
            assert env["EAR_STOCK_WEB_SEPARATE_READER"] == str(int(separate))
            (Path(env["UV_PROJECT_ENVIRONMENT"]) / BUILD["LIB"]).mkdir(parents=True)
        elif "--bundle" in cmd:
            bundle = cmd[cmd.index("--bundle") + 1]
            assert not list(bundle.rglob("ear_restricted_apps.py"))

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setenv("EAR_STOCK_WEB_SEPARATE_READER", str(int(not separate)))
    release = build(
        None,
        tmp_path,
        restricted=True,
        separate_reader=separate,
        postgres_source=True,
        nats_archive=True,
        bwrap_source=True,
        recording_runtime="cpu",
    )
    pins = [cmd[2:] for cmd in calls if "--release-pins" in cmd]
    assert pins == (
        [[ROOT / "tools/build_earmod.py", "--release-pins", release / "official-apps.json"]]
        if separate
        else []
    )
    manager = release / "python/lib/python3.12/ear_restricted_apps.py"
    assert manager.exists() == separate
    if separate:
        assert stat.S_IMODE(manager.stat().st_mode) == 0o444
        assert manager.read_bytes() == (NATIVE / manager.name).read_bytes()


@pytest.mark.parametrize(
    "artifact",
    [
        Path("python") / BUILD["LIB"] / "ear_sequential_records",
        Path("rootfs/python") / BUILD["LIB"] / "ear_sequential_records-0.1.0.dist-info",
        Path("device-packages/ear_api/web_modules/applications/sequential_records"),
        Path("device-template/python") / BUILD["LIB"] / "ear_sequential_records",
    ],
)
def test_never_publish_or_trim_a_contaminated_tree(tmp_path, artifact):
    leak = tmp_path / artifact
    leak.mkdir(parents=True)
    with pytest.raises(ValueError, match="unexpected bundled reader"):
        BUILD["finish_separate_reader"](tmp_path)
    assert leak.is_dir()
    assert not list(tmp_path.rglob("ear_restricted_apps.py"))


@pytest.mark.skipif(
    os.environ.get("EAR_TEST_OFFLINE_WHEELS") != "1",
    reason="requires locked uv wheel and build dependency cache",
)
def test_same_cache_stock_reader_roundtrip(tmp_path, monkeypatch):
    """Exercise real wheel hooks, including RECORD and cache invalidation in both directions."""
    monkeypatch.setenv("UV_OFFLINE", "1")
    for index, separate in enumerate((False, True, False)):
        target = tmp_path / f"packages-{index}"
        BUILD["install_packages"](
            Path(sys.executable), tmp_path / f"venv-{index}", target, separate_reader=separate
        )
        assert bool(list(target.glob("ear_sequential_records-*.dist-info"))) != separate
        assert (target / "ear_sequential_records").is_dir() != separate
        package = target / "ear_api"
        stock = set(discover_installed_modules())
        assert set(discover_installed_modules(package)) == (
            stock - {"sequential_records"} if separate else stock
        )
        assert set(discover_internal_modules(package)) == set(discover_internal_modules())
        assert (target / "ear_device_exchange").is_dir()
        (record,) = target.glob("ear_stock_web-*.dist-info/RECORD")
        rows = list(csv.reader(record.read_text().splitlines()))
        assert any("sequential_records" in name for name, _, _ in rows) != separate
        for name, digest, size in rows:
            if name.startswith("ear_api/"):
                data = (target / name).read_bytes()
                encoded = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=")
                assert digest == "sha256=" + encoded.decode()
                assert size == str(len(data))
        if separate:
            pins = tmp_path / "official-apps.json"
            subprocess.run(
                [
                    sys.executable,
                    "-IBS",
                    "-c",
                    "import sys,runpy;sys.path.insert(0,sys.argv.pop(1));"
                    "runpy.run_path(sys.argv.pop(1),run_name='__main__')",
                    target,
                    ROOT / "tools/build_earmod.py",
                    "--release-pins",
                    pins,
                ],
                cwd=tmp_path,
                check=True,
            )
            assert (
                json.loads(pins.read_bytes())["sequential_records"]
                == hashlib.sha256(reader()).hexdigest()
            )

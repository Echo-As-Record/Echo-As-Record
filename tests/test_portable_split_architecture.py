"""The stock wheel must lose exactly what the independent artifacts deliver."""

import runpy
import sys
import tomllib
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
from ear_api import earmod

from deploy.portable.native import build as native
from tools import build_earmod

WEB = native.REPO / "modules/core/stock_web"
READER, NOTES = "sequential_records", "activity_notes"


@pytest.fixture
def resources(monkeypatch):
    # Hatchling is a build dependency, not part of the pytest environment.
    monkeypatch.setitem(
        sys.modules,
        "hatchling.builders.hooks.plugin.interface",
        SimpleNamespace(BuildHookInterface=object),
    )
    hook = runpy.run_path(str(WEB / "hatch_build.py"))["WebAssetsBuildHook"]
    keys = tomllib.loads((WEB / "pyproject.toml").read_text())["tool"]["uv"]["cache-keys"]
    flags = {key["env"] for key in keys if "env" in key}
    assert {f"EAR_STOCK_WEB_SEPARATE_{key}" for key in ("READER", "ACTIVITY", "RECORDING")} <= flags
    for flag in flags:
        monkeypatch.delenv(flag, raising=False)

    def collect(root, target="wheel"):
        files = {}
        hook.initialize(
            SimpleNamespace(root=root, target_name=target), "standard", {"force_include": files}
        )
        return {Path(dest): Path(src).read_bytes() for src, dest in files.items()}

    return collect


def _write(root, files):
    for name, data in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def _members(blob):
    with ZipFile(BytesIO(blob)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def _recording_wheel(site):
    # Just enough of an installed wheel for the real detach_provider and RECORD check.
    config = native.REPO / "modules/preprocessing/recording/pyproject.toml"
    spec = tomllib.loads(config.read_text())
    names = spec["tool"]["uv"]["build-backend"]["module-name"]
    files = {f"{name}/__init__.py": b"# fixture" for name in names}
    record = f"ear_preprocess_recording-{spec['project']['version']}.dist-info/RECORD"
    files[record] = earmod.wheel_record(files, record)
    _write(site, files)
    return files


def test_unlisted_recording_code_blocks_detach(tmp_path):
    site = tmp_path / "site"
    _recording_wheel(site)
    (site / "ear_adapter/unlisted.py").touch()
    with pytest.raises(ValueError, match="incomplete recording distribution metadata"):
        native.detach_provider(site, tmp_path / "processor")


@pytest.mark.parametrize("apps", [(), (READER,), (NOTES,), (READER, NOTES)])
@pytest.mark.parametrize("recording", [False, True])
def test_split_is_an_exact_partition(tmp_path, monkeypatch, resources, apps, recording):
    stock = resources(WEB)
    staged = tmp_path / "sdist"
    _write(staged, resources(WEB, "sdist"))
    flags = {"separate_reader": READER in apps, "separate_activity": NOTES in apps}
    selected = native.split_applications(
        **flags, restricted=True, core_only=False, recording_only=False
    )
    assert sorted(selected) == sorted(apps)

    removed = {}
    omitted = set()
    for app in selected:
        package = _members(build_earmod.build(app))
        base = Path("ear_api/web_modules/applications") / app / "web"
        removed[base / "manifest.json"] = package["manifest.json"]
        for name, data in package.items():
            if name.startswith("web/"):
                removed[base / Path(name).name] = data
            if name.endswith(".whl"):
                omitted.add(Path(name).name.split("-")[0].replace("_", "-"))
        if app == NOTES:
            worker = Path("ear_api/internal_modules/applications") / app / "activity"
            removed[worker / "manifest.json"] = package["worker/manifest.json"]
    assert ("ear-extraction" in omitted) == (NOTES in apps)

    def sync(cmd, *, env, **kwargs):
        assert cmd[:2] == ["uv", "sync"]
        assert {cmd[i + 1] for i, arg in enumerate(cmd) if arg == "--no-install-package"} == omitted
        for key, value in env.items():
            if key.startswith("EAR_STOCK_WEB_SEPARATE_"):
                monkeypatch.setenv(key, value)
        wheel = resources(WEB)
        assert resources(staged) == wheel
        for app in (READER, NOTES):
            assert any(app in p.parts for p in wheel) == (app not in apps)
        assert any(p.parts[-2:] == ("activity", "manifest.json") for p in wheel) == (
            NOTES not in apps
        )
        assert any("recording" in p.parts for p in wheel) == (not recording)
        _write(Path(env["UV_PROJECT_ENVIRONMENT"]) / native.LIB, wheel)

    monkeypatch.setattr(native, "subprocess", SimpleNamespace(run=sync))
    site = tmp_path / "python" / native.LIB
    native.install_packages(None, tmp_path / "venv", site, **flags, separate_recording=recording)
    if recording:
        files = _recording_wheel(site)
        processor = tmp_path / "processor"
        native.detach_provider(site, processor)
        for name, data in files.items():
            detached = (processor / "site" / name).read_bytes()
            if name.endswith("/RECORD"):  # detach_provider sorts the installed inventory.
                assert sorted(detached.splitlines()) == sorted(data.splitlines())
            else:
                assert detached == data
        base = Path("ear_api/web_modules/preprocessing/recording/web")
        for path in (processor / "installed_modules/recording_upload").iterdir():
            removed[base / path.name] = path.read_bytes()
    retained = {p.relative_to(site): p.read_bytes() for p in site.rglob("*") if p.is_file()}
    assert retained.keys().isdisjoint(removed)
    assert retained | removed == stock
    native.finish_split(tmp_path, selected, restricted=True)


@pytest.mark.parametrize(
    "tree", ["python", "rootfs/python", "device-template/python", "device-packages"]
)
def test_split_rejects_orphan_worker_from_real_package(tmp_path, tree):
    package = _members(build_earmod.build(NOTES))
    (worker,) = [p for p in package if p.startswith("worker/") and p.endswith(".whl")]
    wheel = _members(package[worker])
    (metadata,) = [p for p in wheel if p.endswith("/METADATA")]
    site = tmp_path / tree if tree == "device-packages" else tmp_path / tree / native.LIB
    _write(site, {metadata: wheel[metadata]})
    # Both apps selected: the reader is clean, only the internal tool leaked.
    with pytest.raises(ValueError, match=NOTES):
        native.finish_split(tmp_path, [READER, NOTES], restricted=True)
    assert (site / metadata).is_file()
    assert not list(tmp_path.rglob("ear_restricted_apps.py"))

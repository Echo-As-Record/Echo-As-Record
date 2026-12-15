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
import tomllib
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from ear_api.module_manifests import discover_installed_modules, discover_internal_modules

from tools.build_earmod import build as build_app

ROOT = Path(__file__).resolve().parents[1]
NATIVE = ROOT / "deploy/portable/native"
BUILD = runpy.run_path(str(NATIVE / "build.py"))
WEB = ROOT / "modules/core/stock_web"
ACTIVITY = "activity_notes"
READER = "sequential_records"


@pytest.mark.parametrize(
    ("profile", "message"),
    [
        ({"separate_reader": True, **options}, "--separate-reader requires --restricted stock")
        for options in (
            {},
            {"separate_activity": True},
            {"restricted": True, "core_only": True},
            {"restricted": True, "recording_only": True},
        )
    ]
    + [
        (
            {"separate_activity": True, "restricted": restricted, mode: True},
            "--separate-activity requires stock",
        )
        for restricted in (False, True)
        for mode in ("core_only", "recording_only")
    ],
)
def test_invalid_split_before_build_or_export(tmp_path, monkeypatch, profile, message):
    monkeypatch.setitem(sys.modules, "build", SimpleNamespace(**BUILD))
    release = runpy.run_path(str(NATIVE / "release.py"))["release"]
    with pytest.raises(ValueError, match=message):
        BUILD["build"](None, tmp_path, **profile)
    with pytest.raises(ValueError, match=message):
        release("HEAD", None, None, None, tmp_path, tmp_path, **profile)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    ("restricted", "apps", "minimal"),
    [
        (False, [], None),
        (False, [ACTIVITY], None),
        (True, [], None),
        (True, [READER], None),
        (True, [ACTIVITY], None),
        (True, [ACTIVITY, READER], None),
        (False, [], "core"),
        (False, [], "recording"),
        (True, [], "core"),
        (True, [], "recording"),
    ],
)
def test_package_selection_pins_and_host_only_manager(
    tmp_path, monkeypatch, restricted, apps, minimal
):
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
            assert cmd[3:5] == ["--package", "ear-api"]
            if minimal == "core":
                assert "--extra" not in cmd
            else:
                assert cmd[5:7] == ["--extra", minimal or "stock"]
            omitted = {cmd[i + 1] for i, arg in enumerate(cmd) if arg == "--no-install-package"}
            expected = {"ear-sequential-records"} if READER in apps else set()
            if ACTIVITY in apps:
                expected.update(("ear-activity-notes", "ear-extraction"))
            assert omitted == expected
            assert env["EAR_STOCK_WEB_SEPARATE_READER"] == str(int(READER in apps))
            assert env["EAR_STOCK_WEB_SEPARATE_ACTIVITY"] == str(int(ACTIVITY in apps))
            (Path(env["UV_PROJECT_ENVIRONMENT"]) / BUILD["LIB"]).mkdir(parents=True)
        elif "--bundle" in cmd:
            bundle = cmd[cmd.index("--bundle") + 1]
            assert not list(bundle.rglob("ear_restricted_apps.py"))
        elif "-IBc" in cmd:
            compile(cmd[2], "probe", "exec")
            assert cmd[3:] == [minimal or "stock", *apps]

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setenv("EAR_STOCK_WEB_SEPARATE_READER", str(int(READER not in apps)))
    monkeypatch.setenv("EAR_STOCK_WEB_SEPARATE_ACTIVITY", str(int(ACTIVITY not in apps)))
    release = build(
        None,
        tmp_path,
        restricted=restricted,
        separate_reader=READER in apps,
        separate_activity=ACTIVITY in apps,
        core_only=minimal == "core",
        recording_only=minimal == "recording",
        postgres_source=True,
        nats_archive=True,
        bwrap_source=True,
        recording_runtime=None if minimal == "core" else "cpu",
    )
    assert any(ROOT / "deploy/portable/stock_grants.py" in cmd for cmd in calls) == (
        minimal is None
    )
    pins = [cmd[2:] for cmd in calls if "--release-pins" in cmd]
    if apps or (minimal and not restricted):
        assert pins == [
            [
                ROOT / "tools/build_earmod.py",
                "--release-pins",
                release / "official-apps.json",
                *(arg for app in apps for arg in ("--module", app)),
            ]
        ]
    else:
        assert not pins
    manager = release / "python/lib/python3.12/ear_restricted_apps.py"
    assert manager.exists() == (restricted and bool(apps))
    if manager.exists():
        assert stat.S_IMODE(manager.stat().st_mode) == 0o444
        assert manager.read_bytes() == (NATIVE / manager.name).read_bytes()


@pytest.mark.parametrize(
    "tree",
    [
        Path("python") / BUILD["LIB"],
        Path("rootfs/python") / BUILD["LIB"],
        Path("device-packages"),
        Path("device-template/python") / BUILD["LIB"],
    ],
)
@pytest.mark.parametrize(
    ("app", "artifact"),
    [
        (READER, "ear_sequential_records"),
        (READER, "ear_sequential_records-0.1.0.dist-info"),
        (READER, "ear_api/web_modules/applications/sequential_records"),
        (ACTIVITY, "ear_activity_notes"),
        (ACTIVITY, "ear_extraction"),
        (ACTIVITY, "ear_activity_notes-0.1.0.dist-info"),
        (ACTIVITY, "ear_extraction-0.1.0.dist-info"),
        (ACTIVITY, "ear_api/web_modules/applications/activity_notes"),
        (ACTIVITY, "ear_api/internal_modules/applications/activity_notes/activity"),
        (ACTIVITY, "ear_api/internal_modules/extraction/activity"),
    ],
)
def test_never_publish_or_trim_a_contaminated_tree(tmp_path, tree, app, artifact):
    leak = tmp_path / tree / artifact
    leak.mkdir(parents=True)
    with pytest.raises(ValueError, match=f"unexpected bundled {app}"):
        BUILD["finish_split"](tmp_path, [app], restricted=True)
    assert leak.is_dir()
    assert not list(tmp_path.rglob("ear_restricted_apps.py"))


@pytest.mark.parametrize("apps", [[], [READER], [ACTIVITY], [ACTIVITY, READER]])
def test_stock_web_hook_filters_checkout_and_staged_assets(tmp_path, monkeypatch, apps):
    monkeypatch.setitem(
        sys.modules,
        "hatchling.builders.hooks.plugin.interface",
        SimpleNamespace(BuildHookInterface=object),
    )
    hook = runpy.run_path(str(WEB / "hatch_build.py"))["WebAssetsBuildHook"]
    keys = tomllib.loads((WEB / "pyproject.toml").read_text())["tool"]["uv"]["cache-keys"]

    def resources(root, target="wheel"):
        included = {}
        hook.initialize(
            SimpleNamespace(root=root, target_name=target), "standard", {"force_include": included}
        )
        return included

    for key in ("EAR_STOCK_WEB_SEPARATE_READER", "EAR_STOCK_WEB_SEPARATE_ACTIVITY"):
        assert {"env": key} in keys
        monkeypatch.delenv(key, raising=False)
    for source, name in resources(WEB, "sdist").items():
        dest = tmp_path / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(Path(source).read_bytes())
    monkeypatch.setenv("EAR_STOCK_WEB_SEPARATE_READER", str(int(READER in apps)))
    monkeypatch.setenv("EAR_STOCK_WEB_SEPARATE_ACTIVITY", str(int(ACTIVITY in apps)))
    included = set(resources(WEB).values())
    assert set(resources(tmp_path).values()) == included
    assert any("sequential_records/" in path for path in included) == (READER not in apps)
    assert any("activity_notes/web/" in path for path in included) == (ACTIVITY not in apps)
    assert any(path.endswith("/activity/manifest.json") for path in included) == (
        ACTIVITY not in apps
    )
    assert any("preprocessing/recording/" in path for path in included)


@pytest.mark.skipif(
    os.environ.get("EAR_TEST_OFFLINE_WHEELS") != "1",
    reason="requires locked uv wheel and build dependency cache",
)
def test_same_cache_stock_reader_roundtrip(tmp_path, monkeypatch):
    """Exercise real wheel hooks, including RECORD and cache invalidation in both directions."""
    monkeypatch.setenv("UV_OFFLINE", "1")
    for index, apps in enumerate(([], [READER], [ACTIVITY, READER], [ACTIVITY], [])):
        target = tmp_path / f"packages-{index}"
        BUILD["install_packages"](
            Path(sys.executable),
            tmp_path / f"venv-{index}",
            target,
            separate_reader=READER in apps,
            separate_activity=ACTIVITY in apps,
        )
        for package, app in [(READER, READER), (ACTIVITY, ACTIVITY), ("extraction", ACTIVITY)]:
            assert bool(list(target.glob(f"ear_{package}-*.dist-info"))) == (app not in apps)
            assert (target / f"ear_{package}").is_dir() == (app not in apps)
        package = target / "ear_api"
        assert set(discover_installed_modules(package)) == set(discover_installed_modules()) - set(
            apps
        )
        internal = set(discover_internal_modules())
        if ACTIVITY in apps:
            internal.remove("activity")
        assert set(discover_internal_modules(package)) == internal
        assert (target / "ear_device_exchange").is_dir()
        assert (target / "ear_llm_gateway").is_dir()
        (record,) = target.glob("ear_stock_web-*.dist-info/RECORD")
        rows = list(csv.reader(record.read_text().splitlines()))
        for app in (READER, ACTIVITY):
            assert any(app in name for name, _, _ in rows) == (app not in apps)
        for name, digest, size in rows:
            if name.startswith("ear_api/"):
                data = (target / name).read_bytes()
                encoded = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=")
                assert digest == "sha256=" + encoded.decode()
                assert size == str(len(data))
        if apps:
            pins = tmp_path / f"official-apps-{index}.json"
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
                    *(arg for app in apps for arg in ("--module", app)),
                ],
                cwd=tmp_path,
                check=True,
            )
            assert json.loads(pins.read_bytes()) == {
                app: hashlib.sha256(build_app(app)).hexdigest() for app in apps
            }

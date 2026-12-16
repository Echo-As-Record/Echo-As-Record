"""Opt-in: immutable native host, real browser accounts and installed official wheel."""

import hashlib
import json
import os
import runpy
import socket
import subprocess
import sys
import sysconfig
from pathlib import Path

import httpx
import pytest

HERE = Path(__file__).parent
CONTROLS = "/v1/settings/module-controls"


def _fingerprint(root: Path) -> str:
    h = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        h.update(str(path.relative_to(root)).encode() + b"\0")
        h.update(str(path.lstat().st_mode).encode() + b"\0")
        if path.is_symlink():
            h.update(os.readlink(path).encode())
        elif path.is_file():
            with path.open("rb") as f:
                h.update(hashlib.file_digest(f, "sha256").digest())
    return h.hexdigest()


@pytest.mark.parametrize("application", ["sequential_records", "activity_notes"])
def test_official_lifecycle_in_relocated_core(tmp_path, application):
    archive = os.environ.get("EAR_PORTABLE_CORE_ARCHIVE")
    if not archive:
        pytest.skip("requires --core-only --without-earlink and EAR_PORTABLE_CHROME")
    from tools.build_earmod import build

    tail = "source-timeline" if application == "sequential_records" else "timeline"
    routes = (f"/v1/{tail}", f"/v1/apps/{application}/{tail}")
    asset = f"/results/module-assets/{application}/{application.replace('_', '-')}.js"
    native = runpy.run_path(str(HERE / "test_portable_native_release.py"))
    ui = runpy.run_path(str(HERE / "portable_browser_acceptance.py"))
    extract = runpy.run_path(str(HERE / "test_portable_module_releases.py"))["_extract"]
    core = extract(archive, tmp_path / "base", bare=True)
    before = _fingerprint(core.parent)
    package = tmp_path / "reader.earmod"
    package.write_bytes(build(application))
    env = {"HOME": str(tmp_path), "PATH": ""}
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    owner = tmp_path / ".local/state/ear-portable/handoff/owner.json"
    slots = tmp_path / ".local/share/ear-portable/official"
    process, request = native["production_process"], native["request"]

    def cli(*args, reject=False):
        result = subprocess.run(
            [core, "module", *args],
            env=env,
            cwd=tmp_path,
            timeout=15,
            text=True,
            capture_output=True,
        )
        assert (result.returncode != 0) == reject, result.stderr
        return result.stdout

    def inspect(user, *, visible, installed=True):
        with httpx.Client(base_url=origin, trust_env=False, headers=user.headers) as web:
            controls = web.get(CONTROLS).json()["modules"]
            assert [row["id"] for row in controls] == ([application] if installed else [])
            views = web.get("/v1/web-views").json()["modules"]
            assert [view["id"] for view in views] == ([application] if visible else [])
            replies = [web.get(path) for path in routes]
            assert [r.status_code for r in replies] == [200 if visible else 404] * 2
            if visible:
                assert replies[0].json() == replies[1].json()
                if application == "sequential_records":
                    assert "transcript_segment" in replies[0].json()["kinds"]
                else:
                    assert replies[0].json()["items"] == []

    def switch(user, enabled, revision):
        with httpx.Client(base_url=origin, trust_env=False, headers=user.headers) as web:
            result = web.put(
                f"{CONTROLS}/{application}",
                headers={"Origin": origin},
                json={"enabled": enabled, "expected_revision": revision},
            )
            assert result.status_code == 200

    assert json.loads(cli("list")) == []
    with process(core, env, port, tmp_path):
        users = ui["exercise"](
            os.environ["EAR_PORTABLE_CHROME"], port, owner, with_stock_switch=False
        )
        a, b = users
        inspect(a, visible=False, installed=False)
        cli("install", package, reject=True)
    invalid = tmp_path / "changed.earmod"
    invalid.write_bytes(package.read_bytes() + b"!")
    cli("install", invalid, reject=True)
    assert json.loads(cli("list")) == []
    cli("install", package)
    cli("install", package, reject=True)
    assert json.loads(cli("info", application))["enabled"] is False
    with process(core, env, port, tmp_path):
        inspect(a, visible=False)
        assert request(port, asset)[0] == 404
    cli("enable", application)
    with process(core, env, port, tmp_path):
        assert request(port, asset)[0] == 200
        cli("uninstall", application, reject=True)
        switch(a, True, 1)
        inspect(a, visible=True)
        inspect(b, visible=False)
        switch(b, True, 1)
        switch(a, False, 2)
        inspect(a, visible=False)
        inspect(b, visible=True)
    cli("disable", application)
    with process(core, env, port, tmp_path):
        inspect(b, visible=False)
        ui["verify"](port, users)
    cli("uninstall", application)
    assert not tuple(slots.iterdir())
    with process(core, env, port, tmp_path):
        inspect(b, visible=False, installed=False)
        assert request(port, asset)[0] == 404
        ui["verify"](port, users)
    cli("install", package)
    cli("enable", application)
    with process(core, env, port, tmp_path):
        inspect(a, visible=False)
        inspect(b, visible=True)
        ui["verify"](port, users)
    assert _fingerprint(core.parent) == before


def test_standalone_activity_in_real_account_lanes(tmp_path):
    """The test runner may supply test dependencies, never an editable Ear provider."""
    archive = os.environ.get("EAR_PORTABLE_ACTIVITY_ARCHIVE")
    if not archive:
        pytest.skip("requires --separate-activity --without-earlink stock archive")
    from tools.build_earmod import build

    extract = runpy.run_path(str(HERE / "test_portable_module_releases.py"))["_extract"]
    cli = extract(archive, tmp_path / "base", bare=False)
    bundle = cli.parent
    before = _fingerprint(bundle)
    package = tmp_path / "activity_notes.earmod"
    package.write_bytes(build("activity_notes"))
    env = {"HOME": str(tmp_path), "PATH": ""}
    for action, target in [("install", str(package)), ("enable", "activity_notes")]:
        subprocess.run(
            [cli, "module", action, target], env=env, cwd=tmp_path, check=True, timeout=30
        )
    deps = tmp_path / "deps"
    deps.mkdir()
    for item in Path(sysconfig.get_path("purelib")).iterdir():
        if not item.name.startswith(("ear_", "geo_adapter")) and item.suffix != ".pth":
            (deps / item.name).symlink_to(item)
    bootstrap = """
import sys
from pathlib import Path
from importlib.util import find_spec
from zipimport import zipimporter
bundle, registry, deps = map(Path, sys.argv[1:])
sys.path[:0] = [str(bundle/'python/lib/python3.12/site-packages'), str(deps)]
from ear_api import official_apps
assert not find_spec('ear_activity_notes') and not find_spec('ear_extraction')
official_apps.activate(registry, bundle)
from ear_api.managed_extensions import load_managed_catalog
catalog = load_managed_catalog(None, (), workers=('activity',))
assert catalog['activity'].activation_id
assert isinstance(official_apps.active_provider('activity').__loader__, zipimporter)
import pytest
test = 'modules/core/storage/tests/test_portable_bound_flow.py'
raise SystemExit(pytest.main(['-q', '--tb=short', test]))
"""
    subprocess.run(
        [
            sys.executable,
            "-IBS",
            "-c",
            bootstrap,
            bundle,
            tmp_path / ".local/share/ear-portable/official",
            deps,
        ],
        cwd=HERE.parent,
        env={
            **env,
            "EAR_TEST_ACCOUNT_BUNDLE": str(bundle),
            "TMPDIR": str(tmp_path),
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        },
        check=True,
        timeout=240,
    )
    assert _fingerprint(bundle) == before

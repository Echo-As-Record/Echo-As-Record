"""Opt-in non-editable archive matrix: same identity across different module sets."""

import json
import os
import runpy
import socket
import subprocess
import tarfile
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[1]


def _extract(archive, destination, *, bare):
    destination.mkdir(mode=0o700)
    with tarfile.open(archive, "r:gz") as bundle:
        bundle.extractall(destination, filter="data")
    base = destination / "ear-portable"
    probe = subprocess.run(
        [
            base / "python/bin/python3.12",
            "-IBc",
            "from importlib.util import find_spec;from ear_api.module_manifests import "
            "discover_installed_modules;import json;"
            "print(json.dumps([sorted(discover_installed_modules()),"
            "[m for m in ('ear_sequential_records','ear_adapter','ear_extraction',"
            "'ear_collect_legacy','ear_collect_librechat','librechat_adapter',"
            "'ear_device_exchange','earlink','iroh') if find_spec(m)]]))",
        ],
        cwd=destination,
        env={"PATH": ""},
        capture_output=True,
        check=True,
    )
    views, packages = json.loads(probe.stdout)
    assert set(views).isdisjoint({"legacy_ear", "collect_librechat", "librechat"})
    assert set(packages).isdisjoint(
        {"ear_collect_legacy", "ear_collect_librechat", "librechat_adapter"}
    )
    if bare:
        assert not views and not packages
        assert not (base / "device-packages").exists()
    else:
        assert "recording_upload" in views and "ear_adapter" in packages
    return base / "ear"


def test_minimal_release_and_optional_upgrade(tmp_path):
    archive = os.environ.get("EAR_PORTABLE_CORE_ARCHIVE")
    if not archive:
        pytest.skip("requires a built --core-only archive")
    chrome = Path(os.environ["EAR_PORTABLE_CHROME"])
    core = _extract(archive, tmp_path / "base", bare=True)
    native = runpy.run_path(str(Path(__file__).with_name("test_portable_native_release.py")))
    ui = runpy.run_path(str(ROOT / "deploy/portable/accept_browser.py"))
    request, process = native["request"], native["production_process"]
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = {"HOME": str(tmp_path), "PATH": ""}
    subject = "sample-user"
    root = tmp_path / ".local/share/ear-portable/data/personal/resources" / subject
    owner = tmp_path / ".local/state/ear-portable/handoff/owner.json"
    controls = "/v1/settings/module-controls"

    def inventory(token):
        path = "/v1/settings/system/module-controls" if token == secret else controls
        status, response = request(port, path, bearer=token)
        assert status == 200
        return {row["id"] for row in json.loads(response)["modules"]}

    with process(core, env, port, tmp_path):
        secret = json.loads(owner.read_bytes())["credential"]
        assert not inventory(secret)
        with ui["browser"](chrome, port) as driver:
            step = ui["step"]
            user = step(driver, "create", subject=subject, peers=["owner"], token=secret)
            key = user["credential"]
            step(driver, "uninitialized", subject=subject, token=key)
            step(driver, "initialize_any")
            step(driver, "ready", subject=subject)
        assert not inventory(key)
        assert not (root / "spool").exists()
        assert request(port, controls + "/recording_upload", bearer=key)[0] == 404
    with process(core, env, port, tmp_path):
        assert not inventory(secret) and not inventory(key)
        with ui["browser"](chrome, port) as driver:
            step(driver, "login_ready", subject=subject, token=key)
    # Install an application not known to the release. Its executable Web assets
    # are trusted only after the independent deployer grant. No Python is loaded.
    data = root.parents[2]
    releases = data / "extensions"
    releases.mkdir(mode=0o700)
    profile = data / "module-installations.json"
    name = "sample_extension"
    asset = f"/results/module-assets/{name}/sample.js"
    origin = f"http://127.0.0.1:{port}"
    for generation in ("one", "two", "removed"):
        release = releases / generation
        release.mkdir(mode=0o700)
        for module in (name, "unapproved_extension"):
            if generation == "removed" and module == name:
                continue
            folder = release / module
            folder.mkdir(mode=0o700)
            (folder / "manifest.json").write_text(
                json.dumps(
                    {
                        "api_version": 1,
                        "metadata": {
                            "id": module,
                            "name": module,
                            "category": "application",
                            "description": "fixture",
                        },
                        "frontend": {
                            "view_id": module.replace("_", "-"),
                            "label": "Sample",
                            "assets": ["sample.js"],
                        },
                    }
                )
            )
            (folder / "sample.js").write_text(f"/* release {generation} */")
        profile.write_text(json.dumps({"version": 1, "release": generation, "grants": [name]}))
        profile.chmod(0o600)
        with (
            process(core, env, port, tmp_path),
            httpx.Client(
                base_url=origin,
                trust_env=False,
                headers={"Origin": origin, "Authorization": "Bearer " + key},
            ) as client,
        ):
            if generation == "removed":
                assert not inventory(key)
                assert request(port, asset)[0] == 404
                continue
            assert inventory(key) == {name} == inventory(secret)
            if generation == "one":
                reply = client.put(
                    controls + "/" + name, json={"enabled": True, "expected_revision": 1}
                )
                assert reply.status_code == 200
            view = client.get("/v1/web-views").json()["modules"]
            assert [row["id"] for row in view] == [name]
            assert request(port, asset) == (200, f"/* release {generation} */".encode())
            assert request(port, asset.replace(name, "unapproved_extension"))[0] == 404
    stock = os.environ.get("EAR_PORTABLE_NATIVE_ARCHIVE")
    if not stock:
        return
    full = _extract(stock, tmp_path / "stock", bare=False)
    database = root / "spool/intake.sqlite3"
    with process(full, env, port, tmp_path):
        assert "recording_upload" in inventory(key)
        identity = database.stat().st_ino
    with process(core, env, port, tmp_path):
        assert not inventory(key) and not inventory(secret)
        assert database.stat().st_ino == identity
    with process(full, env, port, tmp_path):
        assert "recording_upload" in inventory(key)
        assert database.stat().st_ino == identity

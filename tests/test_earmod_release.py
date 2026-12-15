"""Opt-in: immutable native host, real browser accounts and installed official wheel."""

import hashlib
import json
import os
import runpy
import socket
import subprocess
from pathlib import Path

import httpx
import pytest

HERE = Path(__file__).parent
APP = "sequential_records"
ROUTES = ("/v1/source-timeline", f"/v1/apps/{APP}/source-timeline")
ASSET = f"/results/module-assets/{APP}/sequential-records.js"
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


def test_official_lifecycle_in_relocated_core(tmp_path):
    archive = os.environ.get("EAR_PORTABLE_CORE_ARCHIVE")
    if not archive:
        pytest.skip("requires --core-only --without-earlink and EAR_PORTABLE_CHROME")
    from tools.build_earmod import build

    native = runpy.run_path(str(HERE / "test_portable_native_release.py"))
    ui = runpy.run_path(str(HERE / "portable_browser_acceptance.py"))
    extract = runpy.run_path(str(HERE / "test_portable_module_releases.py"))["_extract"]
    core = extract(archive, tmp_path / "base", bare=True)
    before = _fingerprint(core.parent)
    package = tmp_path / "reader.earmod"
    package.write_bytes(build(APP))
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
            assert [row["id"] for row in controls] == ([APP] if installed else [])
            views = web.get("/v1/web-views").json()["modules"]
            assert [view["id"] for view in views] == ([APP] if visible else [])
            replies = [web.get(path) for path in ROUTES]
            assert [r.status_code for r in replies] == [200 if visible else 404] * 2
            if visible:
                assert replies[0].json() == replies[1].json()
                assert "transcript_segment" in replies[0].json()["kinds"]

    def switch(user, enabled, revision):
        with httpx.Client(base_url=origin, trust_env=False, headers=user.headers) as web:
            result = web.put(
                f"{CONTROLS}/{APP}",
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
    assert json.loads(cli("info", APP))["enabled"] is False
    with process(core, env, port, tmp_path):
        inspect(a, visible=False)
        assert request(port, ASSET)[0] == 404
    cli("enable", APP)
    with process(core, env, port, tmp_path):
        assert request(port, ASSET)[0] == 200
        cli("uninstall", APP, reject=True)
        switch(a, True, 1)
        inspect(a, visible=True)
        inspect(b, visible=False)
        switch(b, True, 1)
        switch(a, False, 2)
        inspect(a, visible=False)
        inspect(b, visible=True)
    cli("disable", APP)
    with process(core, env, port, tmp_path):
        inspect(b, visible=False)
        ui["verify"](port, users)
    cli("uninstall", APP)
    assert not tuple(slots.iterdir())
    with process(core, env, port, tmp_path):
        inspect(b, visible=False, installed=False)
        assert request(port, ASSET)[0] == 404
        ui["verify"](port, users)
    cli("install", package)
    cli("enable", APP)
    with process(core, env, port, tmp_path):
        inspect(a, visible=False)
        inspect(b, visible=True)
        ui["verify"](port, users)
    assert _fingerprint(core.parent) == before

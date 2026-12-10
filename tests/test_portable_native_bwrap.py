"""Build-input and package boundaries; no dependency on account or VM state."""

from __future__ import annotations

import hashlib
import os
import runpy
import stat
import subprocess
import tarfile
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"
BUILDER = runpy.run_path(str(DEPLOY / "portable/native/build_bwrap.py"))


def test_reject_unverified_bwrap_source_before_build(tmp_path):
    archive = tmp_path / "source.tar.xz"
    archive.write_bytes(b"not verified")
    with pytest.raises(ValueError, match="wrong Bubblewrap"):
        BUILDER["verify_source"](archive)
    with pytest.raises(ValueError, match="wrong Bubblewrap"):
        BUILDER["build_bwrap"](archive, tmp_path / "work", tmp_path / "release")
    assert list(tmp_path.iterdir()) == [archive]


def test_control_includes_runtime_modules_but_no_test_scripts(tmp_path):
    deploy = tmp_path / "deploy"
    module_names = (
        "account-runtime/provision_accounts.py",
        "account-runtime/provision_local.py",
        "account-runtime/provision_lane_socket.py",
        "account-runtime/managed_module_tick.py",
        "account-runtime/account_model_policy.py",
        "portable/control.py",
        "portable/modules.py",
        "portable/model_policy.py",
        "portable/ports.py",
        "portable/devices.py",
        "portable/link.py",
        "portable/bridge.py",
        "portable/jetstream.py",
        "portable/runtime.py",
        "portable/isolation/jail.py",
        "portable/isolation/policy.py",
        "portable/isolation/rootfs.py",
    )
    excluded = (
        "portable/new_component.py",  # Unreviewed files do not enter the host by default.
        "account-runtime/recording_slot.py",
        "account-runtime/test_provision.py",
        "portable/offline_probe.py",
        "portable/accept_browser.py",
        "portable/service.py",
        "portable/site.json",
    )
    for name in (*module_names, *excluded):
        src = deploy / name
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_text(name)
    dest = tmp_path / "bundle"
    BUILDER["install_control"](deploy, dest)
    for name in module_names:
        p = dest / "control" / name.removeprefix("account-runtime/")
        assert p.read_text() == name
        assert stat.S_IMODE(p.stat().st_mode) == 0o444
    for name in excluded:
        assert not (dest / "control" / name.removeprefix("account-runtime/")).exists()
    linked = tmp_path / "linked"
    for name in module_names:
        path = linked / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if name == "portable/runtime.py":
            path.symlink_to(deploy / name)
        else:
            path.write_text(name)
    with pytest.raises(ValueError, match="non-regular"):
        BUILDER["install_control"](linked, tmp_path / "other")


def test_verify_native_helper_in_relocated_release(tmp_path):
    raw = os.getenv("EAR_PORTABLE_BWRAP_ARCHIVE")
    if not raw:
        pytest.skip("requires release.py candidate, not a local source interpreter")
    with tarfile.open(raw) as tar:
        tar.extractall(tmp_path, filter="data")
    release = tmp_path / "ear-portable"
    root = release / "rootfs"
    helper = release / "bwrap"
    assert not helper.is_symlink() and not stat.S_IMODE(helper.stat().st_mode) & 0o6022
    assert "security.capability" not in os.listxattr(helper)
    assert subprocess.check_output([helper, "--version"], env={}, text=True).strip() == (
        "bubblewrap " + BUILDER["VERSION"]
    )
    with (release / "notices" / BUILDER["NAME"]).open("rb") as stream:
        assert hashlib.file_digest(stream, "sha256").hexdigest() == BUILDER["SHA256"]
    assert (root / "service.py").read_bytes() == (DEPLOY / "portable/service.py").read_bytes()
    assert not (root / "control").exists()
    for name in ("state", "grants", "tmp"):
        assert not list((root / name).iterdir())
    assert (root / BUILDER["SITE"] / "account_model_policy.py").read_bytes() == (
        DEPLOY / "account-runtime/account_model_policy.py"
    ).read_bytes()
    for name in ("runtime", "bridge", "jetstream"):
        assert (release / "control/portable" / f"{name}.py").read_bytes() == (
            DEPLOY / "portable" / f"{name}.py"
        ).read_bytes()
    subprocess.run(
        [
            release / "python/bin/python3.12",
            "-IBc",
            """
import os,sys
from pathlib import Path
sys.path.insert(0,str(Path.cwd() / 'control'))
import provision_accounts, provision_local, portable.runtime
from portable.isolation.policy import filter_fd
with filter_fd() as descriptor:
    assert os.fstat(descriptor).st_size > 0
assert str(Path.cwd() / 'python/lib/libseccomp.so.2') in Path('/proc/self/maps').read_text()
""",
        ],
        check=True,
        cwd=release,
        env={"PATH": ""},
    )

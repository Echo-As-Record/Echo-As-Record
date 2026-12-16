"""Offline processor transport and lifecycle tests, no live credentials or devices."""

import hashlib
import json
import os
import runpy
import subprocess
from pathlib import Path

import pytest

from deploy.portable.native import ear_native_pack as native

KEY = "recording_upload"
NATIVE = Path(native.__file__).parent


@pytest.fixture
def package(tmp_path, monkeypatch):
    release, parent, tree = (tmp_path / name for name in ("host", "state", "tree"))
    release.mkdir()
    parent.mkdir()
    (tree / "site").mkdir(parents=True)
    (tree / "site/provider.py").write_bytes(b"# synthetic")
    (tree / "recording-jail/work").mkdir(parents=True)
    (tree / "recording-jail/work").chmod(0o711)
    (tree / "empty").touch()
    script = tree / "proxy"
    script.write_bytes(b"x" * (1024 * 1024 + 1))
    script.chmod(0o755)
    archive = tmp_path / "test.earpack"
    with archive.open("xb") as stream:
        native.pack(tree, release, stream, identifier=KEY, media=False)
    archive.chmod(0o600)
    slot = native.Slot(release, parent)
    monkeypatch.setattr(slot, "_check", lambda root, drop: slot.verify(root))
    return slot, archive, release


def test_offline_round_trip_is_separate_from_program_and_user_data(package):
    slot, archive, release = package
    data = slot.root.parent / "retained"
    data.write_bytes(b"history")
    pin = (release / native.POLICY).read_bytes()
    assert slot.current() is None
    for _ in range(2):
        slot.manage(["install", str(archive)])
        assert json.loads(slot.manage(["info", KEY])) == {
            "id": KEY,
            "installed": True,
            "enabled": False,
        }
        assert slot.current() == slot.off
        with pytest.raises(ValueError):
            slot.manage(["install", str(archive)])
        slot.manage(["enable", KEY])
        slot.manage(["enable", KEY])
        assert slot.current() == slot.on
        assert (slot.on / "recording-jail/work").stat().st_mode == 0o40711
        assert (slot.on / "proxy").stat().st_mode == 0o100755
        assert not (slot.on / "empty").read_bytes()
        with pytest.raises(ValueError):
            slot.manage(["uninstall", KEY])
        slot.manage(["disable", KEY])
        slot.manage(["uninstall", KEY])
        assert not list(slot.root.iterdir()) and slot.current() is None
    assert (release / native.POLICY).read_bytes() == pin
    assert data.read_bytes() == b"history"


@pytest.mark.parametrize("fault", ["magic", "header", "content", "short", "long", "mode", "link"])
def test_bad_packages_never_reach_preflight_or_publish(package, fault, monkeypatch):
    slot, archive, _ = package
    monkeypatch.setattr(slot, "_check", lambda *_: pytest.fail("untrusted preflight"))
    raw = bytearray(archive.read_bytes())
    if fault in {"magic", "header", "content"}:
        raw[{"magic": 1, "header": 20, "content": -1}[fault]] ^= 1
    elif fault == "short":
        raw.pop()
    elif fault == "long":
        raw.extend(b"x")
    elif fault == "mode":
        archive.chmod(0o666)
    else:
        archive.with_suffix(".hardlink").hardlink_to(archive)
    archive.write_bytes(raw)
    with pytest.raises(ValueError):
        slot.manage(["install", str(archive)])
    assert not list(slot.root.iterdir())


@pytest.mark.parametrize("fault", ["replace", "extra", "missing", "chmod", "symlink", "both"])
def test_verify_whole_tree_before_activation(package, fault):
    slot, archive, _ = package
    slot.manage(["install", str(archive)])
    impl = slot.off / "site/provider.py"
    if fault == "replace":
        impl.write_bytes(b"X" * impl.stat().st_size)
    elif fault == "extra":
        (slot.off / "recording-jail/work/extra").touch()
    elif fault == "missing":
        impl.unlink()
    elif fault == "chmod":
        impl.chmod(0o666)
    elif fault == "symlink":
        impl.rename(slot.root.parent / "other")
        impl.symlink_to(slot.root.parent / "other")
    else:
        slot.on.mkdir()
        slot.on.chmod(0o755)
    with pytest.raises(ValueError):
        slot.manage(["enable", KEY])
    assert slot.off.is_dir()


def test_preflight_failure_does_not_publish(package, monkeypatch):
    slot, archive, _ = package

    def reject(*_):
        raise subprocess.CalledProcessError(1, "probe")

    monkeypatch.setattr(slot, "_check", reject)
    with pytest.raises(subprocess.CalledProcessError):
        slot.manage(["install", str(archive)])
    assert not list(slot.root.iterdir())


def test_no_per_archive_path_or_privilege_input(package, monkeypatch):
    slot, _, release = package
    pin = release / native.POLICY
    original = json.loads(pin.read_bytes())
    pin.chmod(0o600)
    for path in ("../a", "/etc/test", "a/../b", "./x", "a//b", ""):
        pin.write_text(json.dumps({**original, "entries": {path: [0o755]}}))
        with pytest.raises(ValueError):
            native.Slot(release, slot.root.parent)
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    with pytest.raises(ValueError, match="unprivileged"):
        native.Slot._check(slot, slot.off, None)


@pytest.mark.parametrize("profile", ["core_only", "recording_only"])
def test_stock_only_builder_rejects_conflicting_profiles(tmp_path, monkeypatch, profile):
    monkeypatch.syspath_prepend(str(NATIVE))
    options = {"separate_recording": True, profile: True}
    build = runpy.run_path(str(NATIVE / "build.py"))["build"]
    release = runpy.run_path(str(NATIVE / "release.py"))["release"]
    with pytest.raises(ValueError, match="requires stock"):
        build(None, tmp_path, **options)
    with pytest.raises(ValueError, match="requires stock"):
        release("HEAD", None, None, None, tmp_path, tmp_path, **options)
    assert not list(tmp_path.iterdir())


def test_native_runtime_consumes_only_release_grant(tmp_path, monkeypatch):
    from ear_adapter.bundled import Bundle
    from ear_api import builtins

    monkeypatch.syspath_prepend(str(NATIVE.parents[1] / "account-runtime"))
    from deploy.portable import modules

    slot = tmp_path / "installed"
    digest = hashlib.sha256(b"synthetic").hexdigest()
    grant = {
        "accept_new": True,
        "options": {"sha256": digest, "cuda": False},
        "services": {"storage.recording_publish": 1},
    }
    policy = {"version": 2, "modules": {KEY: grant}}
    monkeypatch.setattr(builtins, "native_roots", lambda: {KEY: slot})
    catalog = modules.load_managed_catalog(None, (), workers=[KEY])
    (item,) = modules._release_plan(tmp_path, catalog, None, policy)
    assert isinstance(item.options, Bundle)
    assert item.options.root == slot / "runtimes" / KEY
    assert item.options.digest == digest
    assert not list(modules._release_plan(tmp_path, {}, None, policy))
    assert not list(modules._release_plan(tmp_path, catalog, None, {"version": 2, "modules": {}}))
    # A mutable site override may authorize a different mode, never bind a native path.
    (override,) = modules.installations(policy, catalog, source=None)
    assert type(override.options) is dict

"""Real files, directory pins and generation flock; no Docker, HTTP or external writes."""

import base64
import hashlib
import json
import os
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "account-runtime")]
try:
    import offline_execution_lock as locks
    import ui_release_receipts as tx
finally:
    del sys.path[:2]


OLD = ["1" * 64, "sha256:" + "2" * 64]
NEW = ["3" * 64, "sha256:" + "4" * 64]


def _paths(root):
    return [root / "installed.json", *[root / "host" / n for n in tx._NAMES[1:]]]


@pytest.fixture
def generation(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(locks, "_HOST", os.geteuid())
    root = tmp_path / "ear-live-v2"
    root.mkdir(mode=0o700)
    host = root / "host"
    host.mkdir(mode=0o700)
    lock = locks.initialize_fresh_lock(host)
    name = "ear-" + hashlib.sha256(os.fsencode(root)).hexdigest()[:12]
    gen = "a" * 64
    units = {
        u: hashlib.sha256(t.encode()).hexdigest() for u, t in tx.descriptors(root, name).items()
    }
    stamp = dict(version=1, profile=tx.PROFILE, generation=gen, api=OLD[0], units=units)
    installed = dict(
        site=dict(name=name, root=str(root), lifecycle_profile=tx.PROFILE),
        containers=dict(api=OLD, pg=["5" * 64, "sha256:" + "6" * 64]),
        docker=dict(target={"id": "synthetic-daemon"}),
        lock=lock,
    )
    binding = dict(
        version=2,
        installation_mode="fresh",
        lifecycle_profile=tx.PROFILE,
        device_never_generation=gen,
        fresh_docker=installed["docker"]["target"],
        api_binds=["unchanged"],
        api_container_id=OLD[0],
        api_image_id=OLD[1],
        **lock,
    )
    for path, obj in zip(_paths(root), [installed, binding, stamp, stamp], strict=True):
        path.write_text(json.dumps(obj, indent=4) + "\n")
        path.chmod(0o600)
    # The module must not reacquire the caller's execution lock.
    fd = locks.acquire_fresh_lock(host, lock)
    assert fd is not None
    try:
        yield root
    finally:
        os.close(fd)


@pytest.mark.parametrize("crash_after", [1, 2, 3, 4])
@pytest.mark.parametrize("forward", [False, True])
def test_resume_or_undo_preserves_exact_bytes(generation, monkeypatch, crash_after, forward):
    root = generation
    paths = _paths(root)
    original = [p.read_bytes() for p in paths]
    snap = json.loads(json.dumps(tx.snapshot(root, OLD, NEW)))
    completed = 0
    real = tx._replace

    def interrupted(*args):
        nonlocal completed
        real(*args)
        completed += 1
        if completed == crash_after:
            raise InterruptedError

    with monkeypatch.context() as m:
        m.setattr(tx, "_replace", interrupted)
        with pytest.raises(InterruptedError):
            tx.apply(root, snap)
    tx.apply(root, snap, forward=forward)
    stable = [p.stat().st_ino for p in paths]
    tx.apply(root, snap, forward=forward)
    assert [p.stat().st_ino for p in paths] == stable
    assert [p.read_bytes() for p in paths] == (
        [base64.b64decode(snap["files"][p.name][1]) for p in paths] if forward else original
    )
    tx.apply(root, snap, forward=False)
    assert [p.read_bytes() for p in paths] == original


@pytest.mark.parametrize(
    "case",
    [
        "hardlink",
        "symlink",
        "permissions",
        "third",
        "corrupt-target",
        "wrong-root",
        "changed-generation",
        "tampered-old",
        "foreign-lock",
        "host-alias",
    ],
)
def test_preflight_never_touches_other_controls_on_drift(generation, case):
    root = generation
    paths = _paths(root)
    snap = tx.snapshot(root, OLD, NEW)
    p = paths[-1]
    if case == "third":
        p.write_bytes(p.read_bytes() + b"\n")
    if case == "symlink":
        twin = p.with_suffix(".original")
        p.rename(twin)
        p.symlink_to(twin)
    if case == "hardlink":
        os.link(p, p.with_suffix(".link"))
    if case == "permissions":
        p.chmod(0o644)
    if case == "corrupt-target":
        entry = snap["files"]["binding.json"]
        obj = json.loads(base64.b64decode(entry[1]))
        obj["api_binds"] = []
        entry[1] = base64.b64encode(json.dumps(obj, sort_keys=True).encode()).decode()
    if case == "wrong-root":
        snap["root"] += "-other"
    if case == "changed-generation":
        snap["dirs"][0][1] += 1
    if case == "tampered-old":
        snap["old"][0] = "7" * 64
    if case == "foreign-lock":
        lock = root / "host/offline-execution/lock"
        lock.write_bytes(b"f" * 64)
    if case == "host-alias":
        (root / "host").rename(root / "other")
        (root / "host").symlink_to("other", target_is_directory=True)
    before = [p.read_bytes() for p in paths]
    with pytest.raises((ValueError, OSError)):
        tx.apply(root, snap)
    assert [p.read_bytes() for p in paths] == before


@pytest.mark.parametrize(
    "case",
    [
        "other-intent",
        "unadmitted",
        "device-site",
        "pg",
        "same-image",
        "mismatched-api",
        "unit-drift",
        "wrong-uid-binding",
    ],
)
def test_snapshot_refuses_unrelated_or_partial_generation(generation, case):
    root = generation
    p = _paths(root)
    index = {
        "other-intent": 2,
        "unadmitted": 0,
        "device-site": 0,
        "pg": 0,
        "same-image": 0,
        "mismatched-api": 1,
        "unit-drift": 2,
        "wrong-uid-binding": 1,
    }[case]
    obj = json.loads(p[index].read_bytes())
    new = NEW.copy()
    if case == "other-intent":
        obj["generation"] = "5" * 64
    if case == "unadmitted":
        obj["site"]["lifecycle_profile"] = None
    if case == "device-site":
        obj["site"]["device_worker_image"] = NEW[1]
    if case == "pg":
        new[0] = obj["containers"]["pg"][0]
    if case == "same-image":
        new[1] = OLD[1]
    if case == "mismatched-api":
        obj["api_container_id"] = "5" * 64
    if case == "wrong-uid-binding":
        obj["smoke_lock_id"] = "f" * 64
    if case == "unit-drift":
        obj["units"] = {k: "0" * 64 for k in obj["units"]}
        p[3].write_text(json.dumps(obj))
    p[index].write_text(json.dumps(obj))
    before = [x.read_bytes() for x in p]
    with pytest.raises((ValueError, OSError)):
        tx.snapshot(root, OLD, new)
    assert [x.read_bytes() for x in p] == before

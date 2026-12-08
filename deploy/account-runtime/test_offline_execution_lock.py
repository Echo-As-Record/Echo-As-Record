"""Temporary local generation, actual flock/syscalls; never opens a deployed lock."""

import fcntl
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import offline_execution_lock as lock
finally:
    sys.path.pop(0)


@pytest.fixture
def host(tmp_path, monkeypatch):
    # Run the same metadata checks using the test account; no chown or sudo.
    monkeypatch.setattr(lock, "_HOST", os.geteuid())
    host = tmp_path / "generation" / "host"
    host.mkdir(parents=True, mode=0o700)
    return host


def test_one_time_initializer_and_cross_process_exclusion(host):
    with ThreadPoolExecutor(2) as pool:
        attempts = [pool.submit(lock.initialize_fresh_lock, host) for _ in range(2)]
    successes = [r.result() for r in attempts if r.exception() is None]
    assert len(successes) == 1
    pin = successes[0]
    path = Path(pin["smoke_path"])
    assert path == host / "offline-execution" / "lock"
    assert lock.fresh_lock_fields(host, pin) == pin
    assert path.stat().st_mode & 0o777 == 0o600 and path.parent.stat().st_mode & 0o777 == 0o700
    code = """
import fcntl, sys
with open(sys.argv[1], 'rb') as f:
    try: fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError: sys.exit(42)
"""
    fd = lock.acquire_fresh_lock(host, pin)
    assert fd is not None
    try:
        assert not os.get_inheritable(fd)
        assert os.path.samestat(os.fstat(fd), path.stat())
        assert lock.fresh_lock_fields(host, pin) == pin  # verify never steals/releases
        assert lock.acquire_fresh_lock(host, pin) is None
        assert subprocess.run([sys.executable, "-I", "-c", code, path], timeout=5).returncode == 42
    finally:
        os.close(fd)
    assert subprocess.run([sys.executable, "-I", "-c", code, path], timeout=5).returncode == 0
    assert lock.fresh_lock_fields(host, pin) == pin


@pytest.mark.parametrize(
    "case",
    (
        "missing",
        "replacement",
        "reused-number",
        "symlink",
        "dir-symlink",
        "host-symlink",
        "hardlink",
        "fifo",
        "mode",
        "dir-mode",
        "host-mode",
        "ancestor-mode",
        "wrong-pin",
        "bool-pin",
        "wrong-id",
        "missing-path",
        "other-generation",
        "uid",
        "gid",
    ),
)
def test_resume_and_acquire_never_repair_or_adopt(host, monkeypatch, case):
    pin = lock.initialize_fresh_lock(host)
    path = Path(pin["smoke_path"])
    original = path.read_bytes()
    if case in {"missing", "replacement", "symlink", "fifo"}:
        kept = path.rename(path.with_name("retired"))
        if case == "replacement":
            path.write_bytes(original)
            path.chmod(0o600)
        elif case == "symlink":
            path.symlink_to(kept)
        elif case == "fifo":
            os.mkfifo(path, mode=0o600)
    elif case == "reused-number":
        # Same dev/ino and permissions cannot authenticate an unrelated lock.
        path.write_bytes(b"0" * 64)
    elif case in {"dir-symlink", "host-symlink"}:
        target = path.parent if case == "dir-symlink" else host
        kept = target.rename(target.with_name("retired"))
        target.symlink_to(kept, target_is_directory=True)
    elif case == "hardlink":
        os.link(path, host / "other-name")
    elif case == "mode":
        path.chmod(0o644)
    elif case in {"dir-mode", "host-mode", "ancestor-mode"}:
        {"dir-mode": path.parent, "host-mode": host, "ancestor-mode": host.parent}[case].chmod(
            0o770
        )
    elif case == "wrong-pin":
        pin["smoke_inode"] += 1
    elif case == "bool-pin":
        pin["smoke_device"] = False
    elif case == "wrong-id":
        pin["smoke_lock_id"] = "f" * 64
    elif case == "missing-path":
        pin.pop("smoke_path")
    elif case == "other-generation":
        host = host.with_name("other-host")
        host.mkdir(mode=0o700)
        lock.initialize_fresh_lock(host)
    else:
        actual_fstat = os.fstat

        def wrong_owner(fd):
            i = actual_fstat(fd)
            if i.st_ino != pin["smoke_inode"]:
                return i
            fields = {key: getattr(i, key) for key in dir(i) if key.startswith("st_")}
            return SimpleNamespace(**(fields | {"st_" + case: lock._HOST + 1}))

        monkeypatch.setattr(lock, "os", SimpleNamespace(**(vars(os) | {"fstat": wrong_owner})))
    for op in (lock.fresh_lock_fields, lock.acquire_fresh_lock):
        with pytest.raises((ValueError, OSError)):
            op(host, pin)
    if case == "missing":
        with pytest.raises((ValueError, FileExistsError)):
            lock.initialize_fresh_lock(host)
        assert not path.exists()
    elif case == "replacement":
        with path.open("rb") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_refuses_after_lock_directory_lost_from_populated_generation(host):
    lock.initialize_fresh_lock(host)
    (host / "generation-receipt").touch()
    (host / "offline-execution").rename(host.parent / "retired")
    with pytest.raises(ValueError):
        lock.initialize_fresh_lock(host)
    assert not (host / "offline-execution").exists()

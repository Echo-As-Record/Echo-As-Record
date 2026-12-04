"""Synthetic Storage identity only; no recognition, upload or external calls."""

from __future__ import annotations

import errno
import fcntl
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest
from ear_adapter.recording_intake import RecordingIntake
from ear_api.account_directory import AccountDirectory
from ear_api.account_module_controls import AccountModuleControls, ModulePreference
from ear_api.module_manifests import discover_installed_modules
from pydantic import SecretStr

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    import mapped_recording as gate
    import recording_slot
    from fair_slot import Binding, FairSlot, Readiness, Snapshot
    from test_recording_slot import Publisher, private, write
finally:
    sys.path.pop(0)

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux recording executor")


@dataclass
class Lane:
    root: Path
    directory: AccountDirectory
    admin: SecretStr
    controls: AccountModuleControls
    publisher: Publisher

    def disable(self):
        self.directory.disable(self.admin, subject="lane", expected_revision=1)

    def off(self):
        self.controls.update(
            "recording_upload", ModulePreference(enabled=False, expected_revision=2), operator=False
        )

    def run(self, permit=lambda: True):
        return gate.run_lane(self.root, "lane", permit=permit, stopping=lambda: False)


@pytest.fixture
def lane(tmp_path):
    for name in (*gate._RO, *gate._RW):
        private(tmp_path / name)
    directory = AccountDirectory(tmp_path / "directory/accounts.json")
    admin = directory.bootstrap(subject="admin").credential
    user = directory.create(admin, subject="lane").credential
    assert directory.request_initialization(user) == "pending"
    assert directory.finish_initialization("lane", ready=True)
    catalog = discover_installed_modules()
    controls = AccountModuleControls(tmp_path / "policy", "lane", catalog)
    controls.update(
        "recording_upload", ModulePreference(enabled=True, expected_revision=1), operator=False
    )
    RecordingIntake(tmp_path / "spool").arm_new_uploads()
    publisher = Publisher("x" * 43)
    with publisher.serve():
        write(
            tmp_path / "config/recording.json",
            {
                "spool_root": str(tmp_path / "spool"),
                "scratch_dir": str(tmp_path / "scratch"),
                "module_state_dir": str(tmp_path / "worker-policy"),
                "offline_isolated": True,
                "adapter_version": "ear-native/0.1.0+slot-fixture",
                "storage_url": publisher.origin,
                "storage_token": publisher.token,
                "launcher_argv": [sys.executable],
                "ffmpeg_path": sys.executable,
                "ffprobe_path": sys.executable,
            },
        )
        yield Lane(tmp_path, directory, admin, controls, publisher)


@pytest.mark.parametrize("veto", ["lifecycle", "policy", "host"])
def test_real_native_gate_refuses_fresh_change(lane, veto):
    def at_identity():
        if veto == "lifecycle":
            lane.disable()
        if veto == "policy":
            lane.off()

    lane.publisher.at_identity = at_identity
    assert lane.run(lambda: veto != "host") == "refused"
    assert lane.publisher.requests == [("identity", "")]


def test_actual_grant_write_and_flush_are_inside_real_inode_lock(lane, monkeypatch):
    real_popen = subprocess.Popen
    observed = []

    def can_write():
        # Independently opened fd: flock conflicts even in this process. Run in
        # another thread as an API writer would, against the same kernel inode.
        fd = os.open(lane.root / "directory", os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError as exc:
            assert exc.errno == errno.EAGAIN
            return False
        finally:
            os.close(fd)

    def permit():
        assert can_write()
        return True

    class Pipe:
        def __init__(self, inner, pool):
            self.inner, self.pool, self.granted = inner, pool, False

        def write(self, frame):
            if frame == b"grant\n":
                observed.append("write")
                assert not self.pool.submit(can_write).result(timeout=2)
                self.granted = True
            return self.inner.write(frame)

        def flush(self):
            if self.granted:
                observed.append("flush")
                assert not self.pool.submit(can_write).result(timeout=2)
            return self.inner.flush()

        def close(self):
            return self.inner.close()

    with ThreadPoolExecutor(max_workers=1) as pool:

        def popen(*args, **kwargs):
            child = real_popen(*args, **kwargs)
            assert child.stdin is not None

            class Observed:
                def __enter__(self):
                    running = child.__enter__()
                    return SimpleNamespace(
                        stdin=Pipe(running.stdin, pool), stdout=running.stdout, wait=running.wait
                    )

                def __exit__(self, *exc):
                    return child.__exit__(*exc)

            return Observed()

        monkeypatch.setattr(
            recording_slot, "subprocess", SimpleNamespace(Popen=popen, PIPE=-1, DEVNULL=-3)
        )
        assert lane.run(permit) == "idle"
    assert observed == ["write", "flush"]
    assert can_write()
    assert lane.publisher.requests == [("identity", "")]


@pytest.mark.parametrize(
    ("script", "permit", "expected"),
    [
        ('print(\'{"status":"idle"}\')', True, "unknown"),
        ("raise SystemExit(1)", True, "unknown"),
        ('print(\'{"status":"disabled"}\')', True, "disabled"),
        (
            'print(\'{"status":"at_gate"}\', flush=True); '
            "assert input() == 'continue'; print('{\"status\":\"idle\"}')",
            True,
            "idle",
        ),
        (
            'print(\'{"status":"at_gate"}\', flush=True); '
            "assert not __import__('sys').stdin.read(); print('{\"status\":\"refused\"}')",
            False,
            "refused",
        ),
        (
            'print(\'{"status":"at_gate"}\', flush=True); '
            "assert input() == 'continue'; print('{\"status\":\"idle\"}'); print('extra')",
            True,
            "unknown",
        ),
    ],
)
def test_host_protocol_freezes_slot_on_unknown(tmp_path, script, permit, expected):
    slot = FairSlot(
        private(tmp_path / "slot"),
        [
            Binding(
                "lane",
                lambda: Snapshot(Readiness.READY),
                lambda snapshot: gate.call_lane(
                    (sys.executable, "-I", "-B", "-c", script), permit=lambda: permit
                ),
            )
        ],
    )
    slot.initialize()
    with slot.acquire(freeze_on_unknown=True) as lease:
        assert lease is not None
        result = lease.run()
        assert result == expected
        if result in {"unknown", "commit_unknown"}:
            lease.hold()
    assert (slot.pending() is not None) == (expected == "unknown")

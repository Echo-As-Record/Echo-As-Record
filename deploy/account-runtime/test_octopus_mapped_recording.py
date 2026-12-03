"""Synthetic split-UID peers/pipes only; never open real sockets or run native work."""

from __future__ import annotations

import errno
import fcntl
import io
import json
import os
import signal
import socket
import stat
import struct
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from ear_adapter import native_worker_cli as native
from ear_api.account_directory import AccountDirectory
from ear_api.account_module_controls import AccountModuleControls, ModulePreference
from ear_api.module_manifests import discover_installed_modules

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import octopus_mapped_recording as m
    import recording_slot
finally:
    sys.path.pop(0)


@pytest.fixture(autouse=True)
def no_live_operations(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("real socket, child, GPU or namespace operation attempted")

    monkeypatch.setattr(socket, "socket", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(m.launcher.Linux, "__init__", forbidden)
    monkeypatch.setattr(m, "os", SimpleNamespace(**vars(os)))
    monkeypatch.setattr(m.launcher, "os", SimpleNamespace(**vars(os)))
    for name in ("fork", "execve", "setresuid", "setresgid", "setgroups", "chroot"):
        monkeypatch.setattr(m.os, name, forbidden)
        monkeypatch.setattr(m.launcher.os, name, forbidden)


def prepared(monkeypatch):
    events = []
    monkeypatch.setattr(m, "_posture", lambda root: events.append("posture"))
    monkeypatch.setattr(m, "_settings", lambda root: events.append("settings"))
    monkeypatch.setattr(m, "_socket_peer", lambda path: events.append(str(path)))
    monkeypatch.setattr(m.gate, "run_lane", Mock(return_value="idle"))
    return events


def test_fixed_run_prechecks_both_peers_then_delegates_original_gate(monkeypatch):
    events = prepared(monkeypatch)

    def stopping():
        return False

    assert m.run("lane", stopping=stopping) == "idle"
    assert events == [
        "posture",
        "settings",
        "/ear-c32/offline-decode/execution.sock",
        "/ear-c32/offline-recognize/execution.sock",
    ]
    m.gate.run_lane.assert_called_once_with(m._ROOT, "lane", permit=m._permit, stopping=stopping)


@pytest.mark.parametrize("subject", ["", "../lane", "lane/child", "Lane", "lane\n", None, 1])
def test_only_one_exact_valid_subject_before_any_precheck(monkeypatch, subject):
    events = prepared(monkeypatch)
    assert m.run(subject) == "unknown"
    assert not events
    m.gate.run_lane.assert_not_called()


@pytest.mark.parametrize("step", ["_posture", "_settings", "_socket_peer"])
def test_precheck_failure_never_enters_gate_or_reports_no_effect(monkeypatch, step, capsys):
    prepared(monkeypatch)
    monkeypatch.setattr(m, step, Mock(side_effect=ValueError("PRIVATE_CANARY")))
    assert m.run("lane") == "unknown"
    m.gate.run_lane.assert_not_called()
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("stop_after", [0, 1, 2, 3])
def test_stop_before_during_and_after_peer_precheck_is_veto(monkeypatch, stop_after):
    events = prepared(monkeypatch)
    assert m.run("lane", stopping=lambda: len(events) > stop_after) == "stopped"
    m.gate.run_lane.assert_not_called()


@pytest.mark.parametrize("status", [*m.gate._OUTCOMES, "unknown", "bogus"])
def test_preserves_definite_outcomes_but_holds_ambiguous_claim(monkeypatch, status):
    prepared(monkeypatch)
    m.gate.run_lane.return_value = status
    assert m.run("lane") == ("unknown" if status in {"bogus", "claimed"} else status)


def test_reuses_posture_and_checks_both_host_maps(monkeypatch):
    posture = Mock()
    monkeypatch.setattr(m.gate, "_posture", posture)
    monkeypatch.setattr(m.os, "getgroups", lambda: [])
    reads = []

    def read(path, **kwargs):
        reads.append(path.name)
        return "0 1000 1\n1 100000 65536\n"

    monkeypatch.setattr(m.launcher, "Path", type("MapPath", (type(Path()),), {}))
    monkeypatch.setattr(m.launcher.Path, "read_text", read)
    m._posture(m._ROOT)
    posture.assert_called_once_with(m._ROOT)
    assert reads == ["uid_map", "gid_map"]
    for bad in ("uid_map", "gid_map"):
        monkeypatch.setattr(
            m.launcher.Path,
            "read_text",
            lambda path, bad=bad, **k: (
                "0 0 1\n1 100000 65536\n" if path.name == bad else "0 1000 1\n1 100000 65536\n"
            ),
        )
        with pytest.raises(ValueError):
            m._posture(m._ROOT)


@pytest.mark.parametrize("bad", ["nnp", "caps", "uid", "gid", "groups", "ro", "rw"])
def test_original_uid_nnp_caps_and_exact_ro_rw_paths_not_relaxed(monkeypatch, bad):
    monkeypatch.setattr(m.gate, "os", SimpleNamespace(**vars(os)))
    monkeypatch.setattr(m.gate.os, "getresuid", lambda: (0 if bad == "uid" else 10001,) * 3)
    monkeypatch.setattr(m.gate.os, "getresgid", lambda: (0 if bad == "gid" else 10001,) * 3)
    monkeypatch.setattr(m.gate.os, "getgroups", lambda: [1000] if bad == "groups" else [])
    monkeypatch.setattr(m.os, "getgroups", lambda: [])
    fields = {key: "0" for key in ("CapEff", "CapPrm", "CapBnd", "CapAmb", "CapInh")}
    fields.update(NoNewPrivs="0" if bad == "nnp" else "1")
    if bad == "caps":
        fields["CapBnd"] = "1"
    text = "".join(f"{key}:\t{value}\n" for key, value in fields.items())
    monkeypatch.setattr(m.gate, "open", lambda *a: io.StringIO(text), raising=False)

    def flags(path):
        ro = path.name in m.gate._RO
        if (bad == "ro" and path.name == "config") or (bad == "rw" and path.name == "spool"):
            ro = not ro
        return SimpleNamespace(f_flag=os.ST_RDONLY if ro else 0)

    monkeypatch.setattr(m.gate.os, "statvfs", flags)
    monkeypatch.setattr(m.launcher, "_check_maps", Mock())
    with pytest.raises(ValueError):
        m._posture(m._ROOT)
    m.launcher._check_maps.assert_not_called()


@pytest.fixture
def settings(monkeypatch):
    data = {
        "ffmpeg_path": m._SHIMS[0],
        "ffprobe_path": m._SHIMS[1],
        "launcher_argv": [m._SHIMS[2]],
    }

    class Config:
        def __init__(self, *a, **k):
            pass

        @contextmanager
        def locked(self, *, write):
            assert write is False
            yield 40

        def read(self, directory):
            return json.dumps(data).encode()

    monkeypatch.setattr(m.gate, "PrivateSettingsFile", Config)
    parsed = SimpleNamespace(
        offline_sockets=None,
        ffmpeg=m._SHIMS[0],
        ffprobe=m._SHIMS[1],
        command=(m._SHIMS[2],),
        spool_root=m._ROOT / "spool",
        scratch_dir=m._ROOT / "scratch",
        module_state_dir=m._ROOT / "worker-policy",
    )
    monkeypatch.setattr(m.gate, "_settings_bytes", Mock(return_value=parsed))
    monkeypatch.setattr(m.os, "statvfs", lambda p: SimpleNamespace(f_flag=os.ST_RDONLY))
    return data, parsed


def test_fixed_settings_stock_validation_and_no_socket_override(settings):
    m._settings(m._ROOT)
    m.gate._settings_bytes.assert_called_once()


@pytest.mark.parametrize(
    "change",
    [
        {"ffmpeg_path": "/usr/bin/ffmpeg"},
        {"ffprobe_path": "/ear-c32/offline-decode/ffprobe"},
        {"launcher_argv": ["/usr/bin/python3", m._SHIMS[2]]},
        {"launcher_argv": [m._SHIMS[2], "--socket", "/arbitrary.sock"]},
        {"offline_sockets": {"decode": "/d", "recognize": "/r"}},
    ],
)
def test_rejects_stock_same_uid_socket_mode_and_arbitrary_commands(settings, change):
    data, _ = settings
    data.update(change)
    with pytest.raises(ValueError):
        m._settings(m._ROOT)
    m.gate._settings_bytes.assert_not_called()


@pytest.mark.parametrize("bad", ["missing", "nonexec_mount", "writable", "wrong_root"])
def test_shims_must_exist_in_executable_readonly_bundle(settings, monkeypatch, bad):
    _, parsed = settings
    if bad == "missing":
        m.gate._settings_bytes.side_effect = FileNotFoundError("release bundle missing shims")
    elif bad == "wrong_root":
        parsed.spool_root = Path("/ear-c32/another-spool")
    else:
        flags = os.ST_RDONLY | os.ST_NOEXEC if bad == "nonexec_mount" else 0
        monkeypatch.setattr(m.os, "statvfs", lambda p: SimpleNamespace(f_flag=flags))
    with pytest.raises((ValueError, FileNotFoundError)):
        m._settings(m._ROOT)


@pytest.fixture
def peer(monkeypatch):
    parent = SimpleNamespace(st_dev=7, st_ino=8, st_uid=0, st_gid=0, st_mode=stat.S_IFDIR | 0o711)
    before = SimpleNamespace(
        st_dev=7,
        st_ino=9,
        st_uid=0,
        st_gid=0,
        st_mode=stat.S_IFSOCK | 0o622,
        st_nlink=1,
        st_ctime_ns=100,
    )
    state = SimpleNamespace(
        parent=parent,
        before=before,
        after=before,
        peer=(0, 0, 0),
        flags=15,
        calls=[],
        closed=[],
    )
    calls = state.calls

    @contextmanager
    def opened(path):
        assert path == "/ear-c32/offline-decode"
        try:
            yield 40
        finally:
            state.closed.append("directory")

    class Probe:
        def __enter__(self):
            calls.append("open")
            return self

        def __exit__(self, *args):
            state.closed.append("socket")

        def settimeout(self, value):
            assert value == 1

        def connect(self, path):
            calls.append(path)

        def getsockopt(self, level, option, size):
            assert (level, option, size) == (socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            calls.append("peer")
            return struct.pack("3i", *state.peer)

    def new_socket(family, kind):
        assert (family, kind) == (socket.AF_UNIX, socket.SOCK_STREAM)
        return Probe()  # No send/recv API: this can only be an empty connection.

    count = 0

    def get_socket(directory):
        nonlocal count
        count += 1
        return state.before if count == 1 else state.after

    monkeypatch.setattr(m, "socket", SimpleNamespace(**(vars(socket) | {"socket": new_socket})))
    monkeypatch.setattr(m.launcher, "_open_chain", opened)
    monkeypatch.setattr(m.launcher, "_no_nested_mounts", Mock())
    monkeypatch.setattr(m.launcher, "_check_recording_socket", get_socket)
    monkeypatch.setattr(m.os, "fstat", lambda fd: state.parent)
    monkeypatch.setattr(m.os, "fstatvfs", lambda fd: SimpleNamespace(f_flag=state.flags))
    monkeypatch.setattr(m, "Path", type("PeerPath", (type(Path()),), {}))
    monkeypatch.setattr(m.Path, "stat", lambda p, **k: parent)
    return state


def test_empty_connection_accepts_ns0_host1000_peer_with_invisible_pid(peer):
    m._socket_peer(m.Path("/ear-c32/offline-decode/execution.sock"))
    assert peer.calls == ["open", "/ear-c32/offline-decode/execution.sock", "peer"]
    assert peer.closed == ["socket", "directory"]


@pytest.mark.parametrize(
    "bad",
    [
        "uid",
        "gid",
        "host_uid",
        "host_gid",
        "replaced",
        "nested",
        "owner",
        "mode",
        "writable",
        "exec",
        "socket_device",
    ],
)
def test_wrong_peer_metadata_or_socket_replacement_closes_without_data(peer, monkeypatch, bad):
    if bad in {"uid", "gid", "host_uid", "host_gid"}:
        peer.peer = (
            0,
            1000 if bad == "host_uid" else int(bad == "uid"),
            1000 if bad == "host_gid" else int(bad == "gid"),
        )
    elif bad == "replaced":
        peer.after = SimpleNamespace(**(vars(peer.before) | {"st_ino": 999}))
    elif bad == "nested":
        monkeypatch.setattr(m.launcher, "_no_nested_mounts", Mock(side_effect=ValueError))
    elif bad in {"owner", "mode"}:
        peer.parent = SimpleNamespace(
            **(
                vars(peer.parent)
                | ({"st_uid": 10001} if bad == "owner" else {"st_mode": stat.S_IFDIR | 0o755})
            )
        )
    elif bad == "socket_device":
        peer.before.st_dev = 8
    else:
        peer.flags &= ~(os.ST_RDONLY if bad == "writable" else os.ST_NOEXEC)
    with pytest.raises(ValueError):
        m._socket_peer(m.Path("/ear-c32/offline-decode/execution.sock"))
    assert peer.closed[-1] == "directory"
    if "open" in peer.calls:
        assert peer.closed == ["socket", "directory"]


@pytest.mark.parametrize(
    "status", ["idle", "disabled", "unknown", "commit_unknown", "invalid_config"]
)
def test_main_has_exact_stock_wire_status_and_exit_code(monkeypatch, capsys, status):
    monkeypatch.setattr(sys, "argv", ["octopus_mapped_recording.py", "lane"])
    monkeypatch.setattr(m.os, "umask", Mock())
    monkeypatch.setattr(m.signal, "signal", Mock())
    monkeypatch.setattr(m, "run", lambda subject, **k: status)
    assert m.main() == m.gate._OUTCOMES.get(status, 1)
    assert capsys.readouterr() == (f'{{"status":"{status}"}}\n', "")


@pytest.mark.parametrize("args", [[], ["lane", "--probe"], ["lane", "other"]])
def test_cli_rejects_extra_or_missing_subject_without_prechecks(monkeypatch, capsys, args):
    monkeypatch.setattr(sys, "argv", ["runner", *args])
    monkeypatch.setattr(m, "run", Mock())
    assert m.main() == 2
    m.run.assert_not_called()
    assert capsys.readouterr() == ("", "")


def test_main_stop_signal_only_sets_veto_flag(monkeypatch, capsys):
    handlers = {}
    monkeypatch.setattr(sys, "argv", ["runner", "lane"])
    monkeypatch.setattr(m.os, "umask", Mock())
    monkeypatch.setattr(m.signal, "signal", lambda n, h: handlers.update({n: h}))

    def run(subject, *, stopping):
        assert not stopping()
        handlers[signal.SIGTERM]()
        assert stopping()
        return "stopped"

    monkeypatch.setattr(m, "run", run)
    assert m.main() == 0
    assert capsys.readouterr() == ('{"status":"stopped"}\n', "")


@pytest.mark.parametrize("veto", [None, "lifecycle", "policy", "host"])
def test_stock_grant_write_and_flush_still_use_actual_lifecycle_lock(tmp_path, monkeypatch, veto):
    root = tmp_path
    for name in (*m.gate._RO, *m.gate._RW):
        (root / name).mkdir(mode=0o700)
    directory = AccountDirectory(root / "directory/accounts.json")
    admin = directory.bootstrap(subject="admin").credential
    user = directory.create(admin, subject="lane").credential
    assert directory.request_initialization(user) == "pending"
    assert directory.finish_initialization("lane", ready=True)
    controls = AccountModuleControls(root / "policy", "lane", discover_installed_modules())
    controls.update(
        "recording_upload", ModulePreference(enabled=True, expected_revision=1), operator=False
    )
    document = {
        "spool_root": str(root / "spool"),
        "scratch_dir": str(root / "scratch"),
        "module_state_dir": str(root / "worker-policy"),
        "offline_isolated": True,
        "adapter_version": "ear-native/0.1.0+slot-fixture",
        "storage_url": "http://127.0.0.1:12345",
        "storage_token": "x" * 43,
        "launcher_argv": [m._SHIMS[2]],
        "ffmpeg_path": m._SHIMS[0],
        "ffprobe_path": m._SHIMS[1],
    }
    config = root / "config/recording.json"
    config.write_text(json.dumps(document))
    config.chmod(0o600)
    events = []
    monkeypatch.setattr(m, "_ROOT", root)
    monkeypatch.setattr(m, "_posture", lambda root: None)
    monkeypatch.setattr(m, "_socket_peer", lambda path: events.append("peer"))
    monkeypatch.setattr(m.os, "statvfs", lambda path: SimpleNamespace(f_flag=os.ST_RDONLY))
    monkeypatch.setattr(native, "_executable", lambda path: path)
    monkeypatch.setattr(m.gate, "_executable", lambda path: path)

    def can_write():
        fd = os.open(root / "directory", os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError as exc:
            assert exc.errno == errno.EAGAIN
            return False
        finally:
            os.close(fd)

    def permit():
        assert can_write()  # Host veto/refresh must not run under lifecycle lock.
        events.append("permit")
        return veto != "host"

    # The wrapper explicitly passes its own permit callback to the stock gate.
    monkeypatch.setattr(m, "_permit", permit)

    class Input:
        granted = False

        def write(self, data):
            if bytes(data) == b"grant\n":
                assert not can_write()
                self.granted = True
                events.append("grant-write")
            return len(data)

        def flush(self):
            if self.granted:
                assert not can_write()
                events.append("grant-flush")

        def close(self):
            pass

    class Output:
        first = True

        def readline(self, size):
            if self.first:
                self.first = False
                events.append("native-preflight")
                if veto == "lifecycle":
                    directory.disable(admin, subject="lane", expected_revision=1)
                if veto == "policy":
                    controls.update(
                        "recording_upload",
                        ModulePreference(enabled=False, expected_revision=2),
                        operator=False,
                    )
                return recording_slot._AWAITING
            status = "idle" if veto is None else "refused"
            return json.dumps(recording_slot._REPORT | {"status": status}).encode() + b"\n"

        def close(self):
            pass

    class Child:
        stdin, stdout = Input(), Output()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def wait(self):
            assert can_write()  # No child wait under lifecycle fence.
            return 0

    monkeypatch.setattr(
        recording_slot,
        "subprocess",
        SimpleNamespace(Popen=lambda *a, **k: Child(), PIPE=-1, DEVNULL=-3),
    )
    assert m.run("lane") == ("idle" if veto is None else "refused")
    assert events[:4] == ["peer", "peer", "native-preflight", "permit"]
    assert events[4:] == (["grant-write", "grant-flush"] if veto is None else [])
    assert can_write()

"""Fixed shim proofs; opt-in kernel fixture uses ONLY disposable synthetic sockets.

EAR_C32_TEST_OFFLINE_KERNEL=1 enables real maps/mounts/PID ns/chroot/exec.
No model, decoder executable, Docker, production socket or live data is used.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

HERE = Path(__file__).resolve().parent
TOOLS = HERE.parents[1] / "tools"
sys.path[:0] = [str(HERE), str(TOOLS)]
try:
    import ear_recording_offline as stock
    import octopus_mapped_offline as m
finally:
    del sys.path[:2]

_MAP = "0 1000 1\n1 100000 65536\n"
_MOUNT = "10 1 0:7 / /proc ro,nosuid,nodev,noexec - proc proc ro,subset=pid\n"


@pytest.fixture
def posture(monkeypatch):
    state = SimpleNamespace(
        uid_map=_MAP,
        gid_map=_MAP,
        mountinfo=_MOUNT,
        uid=(10001,) * 3,
        gid=(10001,) * 3,
        groups=[],
        owner=65534,
        group=65534,
        ino=1,
        dev=os.makedev(0, 7),
        mode=stat.S_IFDIR | 0o555,
        flags=os.ST_RDONLY | os.ST_NOSUID | os.ST_NODEV | os.ST_NOEXEC,
    )
    monkeypatch.setattr(m, "os", SimpleNamespace(**vars(os)))
    monkeypatch.setattr(m.os, "getresuid", lambda: state.uid)
    monkeypatch.setattr(m.os, "getresgid", lambda: state.gid)
    monkeypatch.setattr(m.os, "getgroups", lambda: state.groups)
    monkeypatch.setattr(m.os, "statvfs", lambda p: SimpleNamespace(f_flag=state.flags))

    def read(path, **kwargs):
        assert str(path) in {"/proc/self/uid_map", "/proc/self/gid_map", "/proc/self/mountinfo"}
        return getattr(state, path.name)

    def info(path):
        assert str(path) == "/proc"
        return SimpleNamespace(
            st_uid=state.owner,
            st_gid=state.group,
            st_mode=state.mode,
            st_ino=state.ino,
            st_dev=state.dev,
        )

    monkeypatch.setattr(m.Path, "read_text", read)
    monkeypatch.setattr(m.Path, "lstat", info)
    return state


def test_mapping_and_dynamic_non_sentinel_proof_without_proc_sys(posture):
    m._check_explicit_uid(0)
    posture.owner, posture.group = 12345, 54321  # No hardcoded overflow value.
    m._check_explicit_uid(0)
    assert m.ID_MAP == ((0, 1000, 1), (1, 100000, 65536))
    assert 10001 - 1 + 100000 == 110000


@pytest.mark.parametrize(
    "field,value",
    [
        ("uid_map", "0 0 4294967295\n"),
        ("gid_map", "0 1000 1\n1 100001 65536\n"),
        ("uid_map", "0 1000 1\n1 100000 65535\n"),
        ("gid_map", "bad"),
        ("owner", 0),
        ("group", 0),
        ("uid", (0, 0, 0)),
        ("gid", (10001, 0, 10001)),
        ("groups", [10001]),
        ("ino", 2),
        ("dev", os.makedev(0, 8)),
        ("mode", stat.S_IFLNK | 0o777),
        ("flags", os.ST_NOSUID | os.ST_NODEV | os.ST_NOEXEC),
        ("mountinfo", ""),
        ("mountinfo", _MOUNT + _MOUNT),
        ("mountinfo", _MOUNT.replace(" - proc ", " - tmpfs ")),
        ("mountinfo", _MOUNT.replace(" / /proc ", " /123 /proc ")),
        ("mountinfo", _MOUNT.replace(",subset=pid", "")),
        ("mountinfo", _MOUNT + "11 10 0:8 / /proc/self ro - tmpfs tmpfs ro\n"),
    ],
)
def test_invalid_identity_or_sentinel_evidence_rejected(posture, field, value):
    setattr(posture, field, value)
    with pytest.raises(ValueError):
        m._check_explicit_uid(0)


@pytest.mark.parametrize("uid", [None, 1, 65534, True, "0"])
def test_only_fixed_expected_uid(posture, uid):
    with pytest.raises(ValueError):
        m._check_explicit_uid(uid)


@pytest.mark.parametrize(
    "pid,uid,gid", [(0, 0, 0), (123, 0, 0), (0, 10001, 0), (0, 0, 10001), (0, 65534, 65534)]
)
def test_actual_peer_checks_both_ids_and_allows_invisible_pid(posture, pid, uid, gid):
    sock = Mock()
    sock.getsockopt.return_value = struct.pack("=iII", pid, uid, gid)
    if (uid, gid) == (0, 0):
        m._peer(sock, 0)
    else:
        with pytest.raises(ValueError):
            m._peer(sock, 0)
    sock.getsockopt.assert_called_once_with(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)


def test_sentinel_rejected_before_peer_can_authorize(posture):
    posture.owner = 0
    sock = Mock()
    with pytest.raises(ValueError):
        m._peer(sock, 0)
    sock.getsockopt.assert_not_called()


def test_adapter_uses_stock_protocol_and_restores_hooks(monkeypatch):
    # The legacy test module also loads this file under its own import spec.
    monkeypatch.setitem(sys.modules, "ear_recording_offline", stock)
    original = stock._check_explicit_uid, stock._peer

    def call(path, name, args, *, server_uid):
        assert path == "/ear-c32/offline-recognize/execution.sock"
        assert name == "recognize" and args == ("synthetic",) and server_uid == 0
        assert stock._check_explicit_uid is m._check_explicit_uid
        assert stock._peer is m._peer
        raise stock.Rejected

    monkeypatch.setattr(stock, "_client_call", call)
    with pytest.raises(stock.Rejected):
        m._client("recognize", ("synthetic",))
    assert (stock._check_explicit_uid, stock._peer) == original


@pytest.mark.parametrize(
    "args", [[], ["client"], ["server"], ["--server-uid", "0"], ["/other/socket", "ffprobe"]]
)
def test_no_general_cli_or_socket_selector(monkeypatch, args):
    client = Mock(side_effect=AssertionError("must not call client"))
    monkeypatch.setattr(m, "_client", client)
    assert m.main(args) == 1
    client.assert_not_called()


@pytest.fixture
def shim_directory(tmp_path, monkeypatch):
    identity = SimpleNamespace(owner=1000, euid=1000)

    class ReleasePath(type(tmp_path)):
        def lstat(self):
            info = super().lstat()
            assert self == tmp_path and info.st_uid == os.geteuid()
            values = list(info)
            values[4] = identity.owner
            return os.stat_result(values)

    # Private module/Path facades, only for this non-kernel installer fixture.
    monkeypatch.setattr(m, "os", SimpleNamespace(**vars(os)))
    monkeypatch.setattr(m.os, "geteuid", lambda: identity.euid)
    tmp_path.chmod(0o755)
    return ReleasePath(tmp_path), identity


@pytest.mark.parametrize("owner,euid", [(0, 1000), (110000, 1000), (1000, 0), (110000, 110000)])
def test_install_shims_refuses_wrong_owner_or_identity(shim_directory, owner, euid):
    directory, identity = shim_directory
    identity.owner, identity.euid = owner, euid
    with pytest.raises(ValueError, match="mapped offline unavailable"):
        m.install_shims(directory)
    assert not list(directory.iterdir())


def test_generated_wrappers_are_fixed_and_no_overwrite(shim_directory):
    tmp_path, _ = shim_directory
    m.install_shims(tmp_path)
    assert {p.name for p in tmp_path.iterdir()} == set(m._SOCKETS)
    for name in m._SOCKETS:
        p = tmp_path / name
        text = p.read_text()
        assert text.startswith("#!/bin/sh\nexec /usr/bin/python3 -I -B -c ")
        assert "/opt/ear-c32" in text and f' {name} "$@"\n' in text
        assert str(HERE) not in text and str(tmp_path) not in text
        assert stat.S_IMODE(p.stat().st_mode) == 0o755
    with pytest.raises(ValueError):
        m.install_shims(tmp_path)


# This child mounts only inside its NEW mount namespace. /usr is a read-only
# local runtime dependency fixture, NOT a production rootfs provenance proof.
# No production launcher/runtime/backend is changed or monkeypatched here.
_KERNEL = r"""
import json, os, subprocess, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import octopus_mapped_launcher as launcher
base = Path(sys.argv[2])
root = base / "root"
linux = launcher.Linux()
last = int(Path("/proc/sys/kernel/cap_last_cap").read_text())
launcher._check_maps()
linux.mount(None, "/", None, launcher._MS_REC | launcher._MS_PRIVATE)
launcher._bind(linux, "/usr", str(root / "usr"), read_only=True, executable=True)
launcher._bind(linux, str(root / "opt"), str(root / "opt"), read_only=True, executable=True)
for source, target in (("d", "offline-decode"), ("r", "offline-recognize")):
    launcher._bind(linux, str(base / source), str(root / "ear-c32" / target), read_only=True)
launcher._mount_proc(linux, str(root / "proc"))
os.chroot(root)
os.chdir("/")
launcher._close_fds()
launcher._drop(linux, last)
assert not os.path.lexists("/proc/sys")
assert os.getresuid() == os.getresgid() == (10001,) * 3 and not os.getgroups()
sys.path.insert(0, "/opt/ear-c32")
import ear_recording_offline as stock
import octopus_mapped_offline as adapter
adapter._check_explicit_uid(0)
try:
    stock._check_explicit_uid(0)
except FileNotFoundError:
    pass
else:
    raise AssertionError("stock incompatibility did not reproduce")
start, end = "2026-01-01T00:00:00.000000Z", "2026-01-01T00:00:01.000000Z"
jobs = [
    ("ffprobe", stock.PROBE_ARGS, b"synthetic-mov", 0, b'{"streams":[]}'),
    ("ffmpeg", stock.pcm_args("aac"), b"synthetic-aac", 0, b"\x00\x01"),
    ("ffmpeg", stock.pcm_args("alac"), b"synthetic-alac", 0, b"\x02\x03"),
    ("recognize", ("--started-at", start, "--ended-at", end), b"R" * 44, 0, b'{"synthetic":true}'),
    ("recognize", ("--started-at", start, "--ended-at", end), b"P" * 44, 3, b""),
    ("ffprobe", stock.PROBE_ARGS, b"failed-probe", 1, b""),
]
reject = sys.argv[3] != "good"
if reject:
    jobs = [("ffprobe", stock.PROBE_ARGS, b"never-send", 1, b"")]
for name, args, data, code, output in jobs:
    command = ("/opt/ear-c32/offline/" + name, *args)
    if name == "recognize":
        result = subprocess.run(command, input=data, capture_output=True, env={}, timeout=10)
    else:
        with os.fdopen(os.memfd_create("synthetic", os.MFD_CLOEXEC), "w+b") as f:
            f.write(data); f.seek(0)
            result = subprocess.run(command, stdin=f, capture_output=True, env={}, timeout=10)
    expected_error = b"mapped offline unavailable\n" if reject else b""
    actual = result.returncode, result.stdout, result.stderr
    assert actual == (code, output, expected_error), result
# These must not open a request socket, let alone alter the fixed peer/path.
for name, args in (("ffprobe", ("--server-uid", "10001")),
                   ("ffmpeg", ("-i", "/arbitrary")),
                   ("recognize", ("/other/socket",))):
    r = subprocess.run(("/opt/ear-c32/offline/" + name, *args), input=b"",
                       capture_output=True, env={}, timeout=10)
    assert r.returncode == 1 and not r.stdout and r.stderr == b"mapped offline unavailable\n"
print(json.dumps({"exec_requests":len(jobs), "proc_sys":False,
                  "sentinel":[os.stat("/proc").st_uid, os.stat("/proc").st_gid]}))
"""


@pytest.mark.skipif(
    os.environ.get("EAR_C32_TEST_OFFLINE_KERNEL") != "1" or sys.platform != "linux",
    reason="opt-in fresh synthetic maps/procfs/chroot/exec/socket test",
)
@pytest.mark.parametrize("peer", ["good", "wrong-uid", "wrong-gid"])
def test_exec_generated_shims_with_real_mapped_credentials_and_subset_pid(peer):
    assert os.getresuid() == os.getresgid() == (1000,) * 3
    # On this host /tmp can have a per-user quota. Caller can select an empty
    # fixture filesystem with TMPDIR; never delete or inspect other test roots.
    with tempfile.TemporaryDirectory(prefix="ear-offline-") as text:
        base = Path(text)
        root = base / "root"
        for name in (
            "usr",
            "opt/ear-c32/offline",
            "proc",
            "ear-c32/offline-decode",
            "ear-c32/offline-recognize",
        ):
            (root / name).mkdir(parents=True, exist_ok=True, mode=0o755)
        for path in (root, *[p for p in root.rglob("*") if p.is_dir()]):
            path.chmod(0o755)
        for name in ("bin", "lib", "lib64", "sbin"):
            (root / name).symlink_to("usr/" + name)
        for source in (HERE / "octopus_mapped_offline.py", TOOLS / "ear_recording_offline.py"):
            shutil.copyfile(source, root / "opt/ear-c32" / source.name)
            (root / "opt/ear-c32" / source.name).chmod(0o644)
        # Exercise the build CLI too, not merely its Python helper.
        subprocess.run(
            (
                sys.executable,
                "-I",
                "-B",
                str(HERE / "octopus_mapped_offline.py"),
                "install-shims",
                str(root / "opt/ear-c32/offline"),
            ),
            check=True,
        )
        listeners = []
        errors, received, denied = [], [], []
        done = threading.Event()

        def exact(conn, count):
            result = b""
            while len(result) < count:
                part = conn.recv(count - len(result))
                assert part
                result += part
            return result

        def serve(listener, lane):
            try:
                while not done.is_set():
                    try:
                        conn, _ = listener.accept()
                    except TimeoutError:
                        continue
                    with conn:
                        conn.settimeout(10)
                        pid, uid, gid = stock._UCRED.unpack(
                            conn.getsockopt(
                                socket.SOL_SOCKET, socket.SO_PEERCRED, stock._UCRED.size
                            )
                        )
                        assert pid > 0 and (uid, gid) == (110000, 110000)
                        if peer != "good":
                            assert conn.recv(1) == b""  # Not even a header may escape.
                            denied.append((uid, gid))
                            continue
                        magic, op, size = stock.FRAME.unpack(exact(conn, stock.FRAME.size))
                        assert magic == stock.MAGIC
                        assert op in (
                            {stock.PROBE, stock.AAC, stock.ALAC}
                            if lane == "d"
                            else {stock.RECOGNIZE}
                        )
                        stamps = exact(conn, stock.TIME_BYTES) if op == stock.RECOGNIZE else b""
                        body = exact(conn, size)
                        received.append((lane, op, body, stamps, uid, gid))
                        if body == b"failed-probe":
                            code, reply = stock.FAILED, b""
                        elif body == b"P" * 44:
                            code, reply = stock.PARTIAL, b""
                        else:
                            code = stock.OK
                            reply = {
                                stock.PROBE: b'{"streams":[]}',
                                stock.AAC: b"\x00\x01",
                                stock.ALAC: b"\x02\x03",
                                stock.RECOGNIZE: b'{"synthetic":true}',
                            }[op]
                        conn.sendall(stock.FRAME.pack(stock.MAGIC, code, len(reply)) + reply)
            except BaseException as error:
                errors.append(error)

        threads = []
        try:
            for lane in ("d", "r"):
                directory = base / lane
                directory.mkdir(mode=0o711)
                directory.chmod(0o711)
                listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                listeners.append(listener)
                listener.bind(str(directory / "execution.sock"))
                (directory / "execution.sock").chmod(0o622)
                if peer == "good":
                    listener.listen(8)
                else:
                    # listen() captures the caller's credentials, independently
                    # of the socket inode's (still host-1000) ownership. Keep
                    # this inherited listener open in the host synthetic server.
                    uid, gid = (10001, 0) if peer == "wrong-uid" else (0, 10001)
                    credential_setup = (
                        "import os,socket,sys; os.setgroups([]); "
                        "g=int(sys.argv[3]); os.setresgid(g,g,g); "
                        "u=int(sys.argv[2]); os.setresuid(u,u,u); "
                        "s=socket.socket(fileno=int(sys.argv[1])); s.listen(8)"
                    )
                    subprocess.run(
                        (
                            "/usr/bin/unshare",
                            "--user",
                            "--map-users",
                            "0:1000:1",
                            "--map-users",
                            "1:100000:65536",
                            "--map-groups",
                            "0:1000:1",
                            "--map-groups",
                            "1:100000:65536",
                            "--setgroups=allow",
                            "--",
                            "/usr/bin/python3",
                            "-I",
                            "-B",
                            "-c",
                            credential_setup,
                            str(listener.fileno()),
                            str(uid),
                            str(gid),
                        ),
                        pass_fds=(listener.fileno(),),
                        capture_output=True,
                        check=True,
                        env={},
                        timeout=10,
                    )
                listener.settimeout(0.1)
                thread = threading.Thread(target=serve, args=(listener, lane))
                threads.append(thread)
                thread.start()
            command = (
                "/usr/bin/unshare",
                "--user",
                "--mount",
                "--pid",
                "--fork",
                "--propagation",
                "private",
                "--map-users",
                "0:1000:1",
                "--map-users",
                "1:100000:65536",
                "--map-groups",
                "0:1000:1",
                "--map-groups",
                "1:100000:65536",
                "--setgroups=allow",
                "--",
                "/usr/bin/python3",
                "-I",
                "-B",
                "-c",
                _KERNEL,
                str(HERE),
                text,
                peer,
            )
            result = subprocess.run(command, capture_output=True, env={}, timeout=60)
            assert result.returncode == 0, result.stderr.decode(errors="replace")
            proof = json.loads(result.stdout)
            assert proof["exec_requests"] == (6 if peer == "good" else 1)
            assert proof["proc_sys"] is False
            assert 0 not in proof["sentinel"]
        finally:
            done.set()
            for thread in threads:
                thread.join(12)
                assert not thread.is_alive()
            for listener in listeners:
                listener.close()
        assert not errors, errors
        if peer != "good":
            assert denied == [(110000, 110000)] and not received
            return
        assert not denied
        assert len(received) == 6
        assert sorted(op for _, op, *_ in received) == [1, 1, 2, 3, 4, 4]
        assert all((uid, gid) == (110000, 110000) for *_, uid, gid in received)
        expected_stamp = b"2026-01-01T00:00:00.000000Z2026-01-01T00:00:01.000000Z"
        assert all(stamps == expected_stamp for _, op, _, stamps, *_ in received if op == 4)

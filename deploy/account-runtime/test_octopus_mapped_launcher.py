"""Synthetic-only launcher verification, no daemons, network, GPU or live roots.

Default tests guard every kernel/child side effect. The ONE explicit opt-in is
EAR_C32_TEST_LAUNCHER_KERNEL=1: fresh local /tmp roots, native static probe,
real user/mount/PID namespaces and procfs. No production config or data is read.
Mock tests do NOT imply kernel or API-view-equivalence acceptance.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import stat
import subprocess
import sys
from contextlib import contextmanager
from dataclasses import FrozenInstanceError, asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

REAL_POPEN = subprocess.Popen

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
try:
    import octopus_mapped_launcher as m
finally:
    sys.path.pop(0)


@pytest.fixture(autouse=True)
def no_live_operations(monkeypatch, request):
    if (
        request.node.name == "test_opt_in_fresh_kernel_fixture"
        and os.environ.get("EAR_C32_TEST_LAUNCHER_KERNEL") == "1"
    ):
        return
    # Isolate os patches from pytest's own FD capture and traceback machinery.
    monkeypatch.setattr(m, "os", SimpleNamespace(**vars(os)))

    def forbidden(*args, **kwargs):
        pytest.fail("test attempted a live namespace/mount/identity/child operation")

    monkeypatch.setattr(m.Linux, "__init__", forbidden)
    monkeypatch.setattr(m.subprocess, "Popen", forbidden)
    for name in (
        "chroot",
        "setresuid",
        "setresgid",
        "setgroups",
        "execve",
        "closerange",
        "dup2",
        "fork",
        "waitpid",
        "kill",
        "_exit",
    ):
        monkeypatch.setattr(m.os, name, forbidden)


def pin(ino=2, *, host=False, immutable=False):
    return m.InodePin(
        7,
        ino,
        1000 if host else 110000,
        1000 if host else 110000,
        stat.S_IFDIR | (0o755 if host else 0o700),
        100 if immutable else None,
        200 if immutable else None,
        4096 if immutable else None,
    )


def bind(target="spool", ino=2, read_only=False):
    return m.DirectoryBind("/srv/mapped/alice/" + target, "/ear-c32/" + target, pin(ino), read_only)


def spec(
    operation="recording", *, subject="alice", extra=(), entrypoint=None, arguments=None, binds=None
):
    return m.LaunchSpec(
        operation,
        subject,
        extra,
        entrypoint or "/opt/ear-c32/mapped_recording.py",
        ("alice",) if arguments is None else arguments,
        (bind(),) if binds is None else binds,
    )


def config(*launches):
    return m.AssemblyConfig(
        1,
        "/usr/bin/python3",
        str(HERE / "octopus_mapped_launcher.py"),
        "/srv/reviewed-rootfs",
        pin(90, host=True, immutable=True),
        "/usr/bin/python3",
        4,
        500,
        True,
        True,
        launches or (spec(),),
    )


def blob(c=None):
    return json.dumps(asdict(c or config()), separators=(",", ":")).encode()


def info(p, *, mapped=False, **changes):
    data = dict(
        st_dev=p.dev,
        st_ino=p.ino,
        st_uid=(p.uid - 99999 if p.uid >= 100000 else 0) if mapped else p.uid,
        st_gid=(p.gid - 99999 if p.gid >= 100000 else 0) if mapped else p.gid,
        st_mode=p.mode,
        st_mtime_ns=p.mtime_ns or 123,
        st_ctime_ns=p.ctime_ns or 456,
        st_size=p.size or 789,
    )
    return SimpleNamespace(**(data | changes))


def test_strict_config_roundtrip_frozen_and_mapping():
    c = config()
    assert m._decode(blob(c)) == c
    with pytest.raises(FrozenInstanceError):
        c.version = 2
    assert m.MAPPED_ID + 99999 == m.MAPPED_HOST_ID == 110000
    assert m.parse_id_map("         0 1000 1\n1 100000 65536\n") == m.ID_MAP


@pytest.mark.parametrize(
    "bad",
    [
        "0 1000 65536\n",
        "0 1000 1\n1 100001 65536\n",
        "0 0 4294967295\n",
        "0 1000 1\n1 100000 65535\n",
        "0 1000 1\n1 100000 65536\n2 3 4\n",
        "bogus",
    ],
)
def test_wrong_maps_fail_closed(bad):
    with pytest.raises(ValueError, match="mapped launcher unavailable"):
        m.parse_id_map(bad)


@pytest.mark.parametrize(
    "field,value",
    [
        ("version", True),
        ("version", 2),
        ("trusted_rootfs_immutable", False),
        ("trusted_network_no_docker", 1),
        ("network_ino", True),
        ("network_dev", -1),
        ("rootfs", "/srv/../root"),
        ("host_script", "relative.py"),
        ("runtime_python", "/tmp/python"),
        ("rootfs", "/srv//root"),
    ],
)
def test_invalid_assembly_values(field, value):
    with pytest.raises(ValueError):
        replace(config(), **{field: value})


@pytest.mark.parametrize("level", ["root", "pin", "spec", "bind", "bind_pin"])
def test_unknown_json_fields_rejected(level):
    data = json.loads(blob())
    node = {
        "root": data,
        "pin": data["rootfs_pin"],
        "spec": data["launches"][0],
        "bind": data["launches"][0]["binds"][0],
        "bind_pin": data["launches"][0]["binds"][0]["pin"],
    }[level]
    node["unexpected"] = "never accepted"
    with pytest.raises(ValueError):
        m._decode(json.dumps(data).encode())


def test_duplicate_missing_keys_and_wrong_containers():
    for raw in (b'{"version":1,"version":1}', b"{}", b"[]"):
        with pytest.raises(ValueError):
            m._decode(raw)
    data = json.loads(blob())
    data["launches"][0]["arguments"] = "not a list"
    with pytest.raises(ValueError):
        m._decode(json.dumps(data).encode())


@pytest.mark.parametrize(
    "changes",
    [
        {"subject": "../bob"},
        {"operation": "shell"},
        {"entrypoint": "/bin/sh"},
        {"extra_argv": ("--bad\0",)},
        {"arguments": ["alice"]},
        {"arguments": ("line\nbreak",)},
        {"entrypoint": "/opt/ear-c32/../evil.py"},
    ],
)
def test_bad_selectors_and_commands(changes):
    with pytest.raises(ValueError):
        replace(spec(), **changes)


def test_only_exact_mapped_private_directory_binds():
    b = bind()
    for changes in (
        {"target": "/run/user/1000"},
        {"source": "/x/../y"},
        {"read_only": 1},
        {"pin": replace(pin(), uid=1000)},
        {"pin": replace(pin(), mode=stat.S_IFDIR | 0o755)},
        {"pin": replace(pin(), ctime_ns=123)},
    ):
        with pytest.raises(ValueError):
            replace(b, **changes)
    with pytest.raises(ValueError):
        replace(pin(), mode=stat.S_IFREG | 0o700)
    with pytest.raises(ValueError):
        replace(spec(), binds=(b, replace(bind("nested", 3), target=b.target + "/child")))
    with pytest.raises(ValueError):
        replace(spec(), binds=(b, replace(bind("other"), source="/srv/alias")))
    with pytest.raises(ValueError):
        replace(config(), launches=(spec(), spec()))
    with pytest.raises(ValueError):
        replace(
            config(),
            launches=(replace(spec(), binds=(replace(b, source="/srv/reviewed-rootfs/x"),)),),
        )


def test_inode_and_metadata_pins_and_uid_translation():
    p = pin()
    p.check(info(p))
    p.check(info(p, mapped=True), mapped=True)
    for name, value in (
        ("st_dev", 8),
        ("st_ino", 55),
        ("st_uid", 1000),
        ("st_gid", 1000),
        ("st_mode", stat.S_IFDIR | 0o755),
    ):
        with pytest.raises(ValueError):
            p.check(info(p, **{name: value}))
    p = pin(host=True, immutable=True)
    p.check(info(p, mapped=True), mapped=True)
    for name in ("st_mtime_ns", "st_ctime_ns", "st_size"):
        with pytest.raises(ValueError):
            p.check(info(p, **{name: 999}))
    captured = m.InodePin.capture(info(p), immutable=True)
    assert captured == p


def test_parent_argv_exact_and_no_passthrough(monkeypatch):
    s = spec(
        "layout",
        subject=None,
        extra=("prepare", "/private/api/api.json"),
        entrypoint="/opt/ear-c32/mapped_lane_layout.py",
        arguments=("prepare", "/private/api/api.json"),
    )
    monkeypatch.setattr(m, "load_assembly", lambda path: config(s))
    argv = m.build_argv("/srv/protected/assembly.json", "layout", extra_argv=s.extra_argv)
    assert argv == (
        "/usr/bin/python3",
        "-I",
        "-B",
        config().host_script,
        "--assembly",
        "/srv/protected/assembly.json",
        "layout",
        *s.extra_argv,
    )
    assert m.validate_argv(argv, "/srv/protected/assembly.json", "layout", extra_argv=s.extra_argv)
    assert m._selector(config(s), argv[6:]) == s
    for bad in ((*argv, "--shell"), argv[1:], " ".join(argv)):
        with pytest.raises(ValueError):
            m.validate_argv(bad, "/srv/protected/assembly.json", "layout", extra_argv=s.extra_argv)
    with pytest.raises(ValueError):
        m.build_argv("/srv/protected/assembly.json", "layout", extra_argv=("publish", "x"))


def test_all_operation_labels_are_registered_not_arbitrary_commands():
    for operation in m.OPERATIONS - {"retained_probe"}:
        s = spec(operation)
        assert config(s).select(operation, "alice") == s
    with pytest.raises(ValueError):
        config().select("exec", "alice", ("/bin/sh",))


def test_unclaimed_builtin_requires_two_ro_exact_roots():
    binds = (bind("registry", 3, True), bind("resources", 4, True))
    s = spec("unclaimed", entrypoint="@unclaimed", arguments=(), binds=binds)
    assert s.subject == "alice"
    for changes in (
        {"subject": None},
        {"arguments": ("evil",)},
        {"binds": (binds[0],)},
        {"binds": (binds[0], bind("resources", 4))},
    ):
        with pytest.raises(ValueError):
            replace(s, **changes)


def test_protected_open_refuses_tmp_ancestor_and_symlinks(tmp_path):
    unsafe = tmp_path / "unsafe-parent"
    unsafe.mkdir(mode=0o700)
    unsafe.chmod(0o777)
    path = unsafe / "assembly.json"
    path.write_bytes(blob())
    path.chmod(0o600)
    with pytest.raises(ValueError):
        m.load_assembly(path)  # Writable ancestors are unsafe, even outside /tmp.
    actual = tmp_path / "actual"
    actual.mkdir()
    link = tmp_path / "link"
    link.symlink_to(actual, target_is_directory=True)
    with pytest.raises(OSError), m._open_chain(str(link / "child")):
        pytest.fail("followed an intermediate symlink")
    with pytest.raises(OSError), m._open_chain(str(link)):
        pytest.fail("followed final symlink")
    with m._open_chain(str(actual)) as fd:
        assert os.fstat(fd).st_ino == actual.stat().st_ino


@pytest.mark.parametrize(
    "change",
    [
        "valid",
        "mode",
        "owner",
        "links",
        "oversize",
        "race",
        "short",
        "race-dev",
        "race-ino",
        "race-gid",
        "race-mtime_ns",
        "race-ctime_ns",
    ],
)
def test_protected_config_metadata_and_read_races(monkeypatch, change):
    raw = blob()
    before = SimpleNamespace(
        st_dev=7,
        st_ino=42,
        st_mode=stat.S_IFREG | 0o600,
        st_uid=1000,
        st_gid=1000,
        st_nlink=1,
        st_size=len(raw),
        st_mtime_ns=100,
        st_ctime_ns=200,
    )
    if change == "mode":
        before.st_mode |= 0o040
    elif change == "owner":
        before.st_uid = 110000
    elif change == "links":
        before.st_nlink = 2
    elif change == "oversize":
        before.st_size = m._MAX_ASSEMBLY + 1
    after = SimpleNamespace(**vars(before))
    if change == "race":
        after.st_nlink = 2
    elif change.startswith("race-"):
        field = "st_" + change.removeprefix("race-")
        setattr(after, field, getattr(before, field) + 1)

    @contextmanager
    def opened(*args, **kwargs):
        yield 42

    monkeypatch.setattr(m, "_open_chain", opened)
    monkeypatch.setattr(m.os, "fstat", Mock(side_effect=[before, after]))
    monkeypatch.setattr(m.os, "read", lambda *args: raw[:-1] if change == "short" else raw)
    if change == "valid":
        assert m._protected_bytes("/srv/assembly.json") == raw
    else:
        with pytest.raises(ValueError, match=r"^mapped launcher unavailable$"):
            m._protected_bytes("/srv/assembly.json")


class FakeLinux:
    def __init__(self):
        self.uid = self.gid = 0
        self.events = []
        self.refuse = False

    def fsuid(self, value=-1):
        old = self.uid
        if value != -1 and not (self.refuse and value == 10001):
            self.uid = value
            self.events.append(("fsuid", value))
        return old

    def fsgid(self, value=-1):
        old = self.gid
        if value != -1:
            self.gid = value
            self.events.append(("fsgid", value))
        return old

    def mount(self, *args):
        self.events.append(("mount", *args))

    def prctl(self, *args):
        self.events.append(("prctl", *args))
        return 0

    def clear_caps(self):
        self.events.append(("clear_caps",))


@pytest.mark.parametrize("raises", [False, True])
def test_mapped_fsuid_is_scoped_and_restored_even_on_bind_failure(raises):
    linux = FakeLinux()
    try:
        with m._mapped_fs(linux):
            assert (linux.uid, linux.gid) == (10001, 10001)
            if raises:
                raise OSError("synthetic source failure")
    except OSError:
        assert raises
    assert (linux.uid, linux.gid) == (0, 0)
    assert linux.events == [("fsgid", 10001), ("fsuid", 10001), ("fsuid", 0), ("fsgid", 0)]


def test_silent_setfsuid_failure_is_not_accepted():
    linux = FakeLinux()
    linux.refuse = True
    with pytest.raises(ValueError), m._mapped_fs(linux):
        pytest.fail("entered with wrong fsuid")
    assert linux.uid == linux.gid == 0


@pytest.mark.parametrize("ro", [False, True])
def test_exact_nonrecursive_private_bind_flags(ro):
    linux = FakeLinux()
    m._bind(linux, "/proc/self/fd/40", "/proc/self/fd/41", read_only=ro)
    assert linux.events == [
        ("mount", "/proc/self/fd/40", "/proc/self/fd/41", None, m._MS_BIND),
        ("mount", None, "/proc/self/fd/41", None, m._MS_PRIVATE),
        (
            "mount",
            None,
            "/proc/self/fd/41",
            None,
            m._MS_REMOUNT | m._MS_BIND | m._SAFE_MOUNT | (m._MS_RDONLY if ro else 0),
        ),
    ]
    assert all(not e[4] & m._MS_REC for e in linux.events)


def test_drop_order_clears_every_group_capability_and_saved_id(monkeypatch):
    linux = FakeLinux()
    for name in ("setgroups", "setresgid", "setresuid"):
        monkeypatch.setattr(m.os, name, lambda *args, n=name: linux.events.append((n, *args)))
    m._drop(linux, 40)
    assert linux.events[0] == ("setgroups", [])
    assert [("prctl", 24, cap) for cap in range(41)] == linux.events[2:43]
    assert linux.events[-6:] == [
        ("prctl", 8, 0),
        ("prctl", 38, 1),
        ("setresgid", 10001, 10001, 10001),
        ("setresuid", 10001, 10001, 10001),
        ("clear_caps",),
        ("prctl", 4, 0),
    ]


def test_setgroups_denied_never_falls_back(monkeypatch):
    linux = FakeLinux()
    monkeypatch.setattr(m.os, "setgroups", Mock(side_effect=PermissionError))
    with pytest.raises(PermissionError):
        m._drop(linux, 40)
    assert linux.events == []


def posture(monkeypatch):
    monkeypatch.setattr(m.os, "getresuid", lambda: (10001,) * 3)
    monkeypatch.setattr(m.os, "getresgid", lambda: (10001,) * 3)
    monkeypatch.setattr(m.os, "getgroups", lambda: [])
    monkeypatch.setattr(m, "_check_maps", Mock())
    monkeypatch.setattr(m, "_check_mounted", Mock())
    monkeypatch.setattr(m.os.path, "lexists", lambda path: False)
    monkeypatch.setattr(m, "_check_proc", Mock())
    monkeypatch.setattr(m, "_check_root", Mock())
    fields = {k: "00000000" for k in ("CapEff", "CapPrm", "CapBnd", "CapAmb", "CapInh")}
    fields.update(NoNewPrivs="1", Uid="10001 10001 10001 10001", Gid="10001 10001 10001 10001")
    monkeypatch.setattr(m, "_status", lambda: fields)
    return fields


def test_postdrop_posture(monkeypatch):
    posture(monkeypatch)
    m.check_posture(spec())
    m._check_maps.assert_called_once()
    m._check_mounted.assert_called_once()


@pytest.mark.parametrize(
    "field,value",
    [
        ("NoNewPrivs", "0"),
        ("Uid", "0 10001 0 10001"),
        ("Gid", "10001 10001 10001 0"),
        *((k, "1") for k in ("CapEff", "CapPrm", "CapBnd", "CapAmb", "CapInh")),
    ],
)
def test_bad_capability_saved_or_fs_identity_posture(monkeypatch, field, value):
    fields = posture(monkeypatch)
    fields[field] = value
    with pytest.raises(ValueError):
        m.check_posture(spec())


@pytest.mark.parametrize("failure", ["groups", "uid", "gid", "home", "docker", "proc"])
def test_no_host_groups_home_daemon_or_proc_escape(monkeypatch, failure):
    posture(monkeypatch)
    if failure == "groups":
        monkeypatch.setattr(m.os, "getgroups", lambda: [1000])
    elif failure in {"uid", "gid"}:
        monkeypatch.setattr(m.os, "getres" + failure, lambda: (0,) * 3)
    elif failure == "proc":
        monkeypatch.setattr(m, "_check_proc", Mock(side_effect=ValueError))
    else:
        monkeypatch.setattr(
            m.os.path,
            "lexists",
            lambda p: p == ("/home" if failure == "home" else "/var/run/docker.sock"),
        )
    with pytest.raises(ValueError):
        m.check_posture(spec())


def test_inherited_fds_above_lowered_limits_are_closed(monkeypatch):
    closed = []
    monkeypatch.setattr(m.os, "listdir", lambda p: ["0", "1", "2", "900000", "3"])

    def close(fd):
        closed.append(fd)
        if fd == 3:
            raise OSError(9, "closed listdir descriptor")

    monkeypatch.setattr(m.os, "close", close)
    m._close_fds()
    assert closed == [900000, 3]


def test_unshare_command_fixed_maps_keeps_real_host_network():
    c = config()
    command = m._unshare_command(
        c,
        "/srv/assembly.json",
        "a" * 64,
        "/tmp/ear-mapped-test",
        (4, 10),
        (4, 11),
        (4, 12),
        c.launches[0],
    )
    assert command[:7] == (
        "/usr/bin/unshare",
        "--user",
        "--mount",
        "--pid",
        "--fork",
        "--propagation",
        "private",
    )
    assert command.count("0:1000:1") == command.count("1:100000:65536") == 2
    assert "--setgroups=allow" in command
    assert "--net" not in command and "--network" not in command
    assert "--pid" in command and "--fork" in command
    assert "--mount-proc" not in command  # Mount only AFTER entering child PID namespace.
    assert not any(x.startswith(("--kill-child", "--forward-signals")) for x in command)
    tail = command[command.index("--_child") + 1 :]
    assert tail[3:9] == ("4", "10", "4", "11", "4", "12")
    assert command[command.index("--") + 1 :][:3] == (c.host_python, "-I", "-B")
    assert "docker" not in " ".join(command)


def test_network_checks_expected_inode_and_refuses_tcp_daemon_without_connect(monkeypatch):
    monkeypatch.setattr(m, "_namespace", lambda name: (4, 500))
    text = "header\n0: 0100007F:1F90 00000000:0000 0A rest\n"  # Synthetic port 8080.
    monkeypatch.setattr(m.Path, "read_text", lambda *args, **kwargs: text)
    m._check_network(config())
    for port in (2375, 2376):
        text = f"header\n0: 00000000:{port:04X} 00000000:0000 0A rest\n"
        with pytest.raises(ValueError):
            m._check_network(config())
    monkeypatch.setattr(m, "_namespace", lambda name: (4, 501))
    with pytest.raises(ValueError):
        m._check_network(config())


def proc_view(monkeypatch):
    monkeypatch.setattr(m, "Path", type("ProcPath", (type(Path()),), {}))
    monkeypatch.setattr(m.os, "getpid", lambda: 1)
    monkeypatch.setattr(m.os, "getppid", lambda: 0)
    monkeypatch.setattr(m.os, "readlink", lambda p: "1")
    monkeypatch.setattr(m.os, "listdir", lambda p: ["1", "self", "thread-self"])
    monkeypatch.setattr(m.Path, "stat", lambda p: SimpleNamespace(st_dev=4, st_ino=700))
    monkeypatch.setattr(
        m.os,
        "statvfs",
        lambda p: SimpleNamespace(f_flag=os.ST_RDONLY | os.ST_NOSUID | os.ST_NODEV | os.ST_NOEXEC),
    )
    monkeypatch.setattr(m.Path, "read_text", lambda *a, **k: "Pid:\t1\nNSpid:\t1\n")


def test_new_procfs_is_mounted_by_pid1_not_host_projected(monkeypatch):
    proc_view(monkeypatch)
    monkeypatch.setattr(m, "_namespace", lambda n: (4, 700))
    linux = FakeLinux()
    assert m._mount_proc(linux, "/tmp/ear-mapped-fixture/proc") == (4, 700)
    assert linux.events == [
        (
            "mount",
            "proc",
            "/tmp/ear-mapped-fixture/proc",
            "proc",
            m._SAFE_MOUNT | m._MS_RDONLY,
            "subset=pid",
        )
    ]
    assert not linux.events[0][4] & m._MS_BIND


@pytest.mark.parametrize(
    "bad",
    [
        "pid",
        "ppid",
        "self",
        "host_tasks",
        "old_projection",
        "nspid",
        "namespace",
        "children",
        "writable",
        "exec",
    ],
)
def test_proc_identity_and_mount_fail_closed(monkeypatch, bad):
    proc_view(monkeypatch)
    if bad == "pid":
        monkeypatch.setattr(m.os, "getpid", lambda: 300)
    elif bad == "ppid":
        monkeypatch.setattr(m.os, "getppid", lambda: 42)
    elif bad == "self":
        monkeypatch.setattr(m.os, "readlink", lambda p: "41234")
    elif bad in {"host_tasks", "old_projection"}:
        monkeypatch.setattr(
            m.os,
            "listdir",
            lambda p: ["1", "self", "thread-self", "41234"] if bad == "host_tasks" else ["self"],
        )
    elif bad == "nspid":
        monkeypatch.setattr(m.Path, "read_text", lambda *a, **k: "Pid:\t1\nNSpid:\t41234 1\n")
    elif bad in {"namespace", "children"}:
        monkeypatch.setattr(
            m.Path,
            "stat",
            lambda p: SimpleNamespace(
                st_dev=4, st_ino=701 if bad == "namespace" or p.name == "pid_for_children" else 700
            ),
        )
    elif bad in {"writable", "exec"}:
        monkeypatch.setattr(
            m.os,
            "statvfs",
            lambda p: SimpleNamespace(f_flag=m._SAFE_MOUNT if bad == "writable" else os.ST_RDONLY),
        )
    with pytest.raises(ValueError):
        m._check_proc(expected=(4, 700))


@pytest.mark.parametrize("bad", ["pid", "ppid", "pending_only"])
def test_never_mount_proc_before_entering_child_pid_namespace(monkeypatch, bad):
    monkeypatch.setattr(m.os, "getpid", lambda: 20 if bad == "pid" else 1)
    monkeypatch.setattr(m.os, "getppid", lambda: 20 if bad == "ppid" else 0)
    monkeypatch.setattr(m, "_namespace", lambda n: (4, 700 if n == "pid" else 701))
    linux = FakeLinux()
    with pytest.raises(ValueError):
        m._mount_proc(linux, "/fixture/proc")
    assert not linux.events


@pytest.mark.parametrize("bad", [None, "root", "cwd", "outside_fd", "fd_error"])
def test_chroot_roots_and_no_outside_fd_proof(monkeypatch, bad):
    def root_stat(path):
        wrong = (bad == "root" and path == "/proc/1/root") or (
            bad == "cwd" and path == "/proc/self/cwd"
        )
        return SimpleNamespace(st_dev=7, st_ino=99 if wrong else 1)

    def fstat(fd):
        if fd > 2 and bad != "outside_fd":
            raise OSError(5 if bad == "fd_error" else 9, "synthetic")
        return SimpleNamespace(st_mode=stat.S_IFIFO)

    monkeypatch.setattr(m.os, "stat", root_stat)
    monkeypatch.setattr(m.os, "listdir", lambda p: ["0", "1", "2", "9"])
    monkeypatch.setattr(m.os, "fstat", fstat)
    if bad:
        with pytest.raises((OSError, ValueError)):
            m._check_root()
    else:
        m._check_root()


@pytest.mark.parametrize("bad", [None, "symlink", "wrong_pin", "no_mapped_boundary"])
def test_open_host0700_before_switching_fsuid_then_walk_relative(monkeypatch, bad):
    linux = FakeLinux()
    opened, closed = [], []
    rows = {
        10: ("/", 0),
        11: ("srv", 0),
        12: ("host-control", 0),
        13: ("mapped", 0 if bad == "no_mapped_boundary" else 10001),
        14: ("alice", 0 if bad == "no_mapped_boundary" else 10001),
        15: ("spool", 0 if bad == "no_mapped_boundary" else 10001),
    }

    def open_part(path, flags, *, dir_fd=None):
        opened.append((path, dir_fd, linux.uid, flags))
        if path == "alice" and bad == "symlink":
            raise OSError("synthetic symlink refusal")
        fd = 9 + len(opened)
        assert path == rows[fd][0]
        return fd

    def fstat(fd):
        return info(pin(), mapped=True, st_uid=rows[fd][1], st_ino=3 if bad == "wrong_pin" else 2)

    monkeypatch.setattr(m.os, "open", open_part)
    monkeypatch.setattr(m.os, "close", closed.append)
    monkeypatch.setattr(m.os, "fstat", fstat)
    b = replace(bind(), source="/srv/host-control/mapped/alice/spool")
    if bad:
        with pytest.raises((OSError, ValueError)), m._open_mapped_source(linux, b):
            pytest.fail("unsafe source accepted")
    else:
        with m._open_mapped_source(linux, b) as fd:
            assert fd == 15 and linux.uid == linux.gid == 10001
        assert [row[2] for row in opened] == [0, 0, 0, 0, 10001, 10001]
        assert [row[1] for row in opened] == [None, 10, 11, 12, 13, 14]
    assert linux.uid == linux.gid == 0
    assert sorted(closed) == list(range(10, 10 + len(opened) - (bad == "symlink")))
    assert all(
        row[3] & os.O_NOFOLLOW and row[3] & os.O_PATH and row[3] & os.O_CLOEXEC for row in opened
    )


@pytest.mark.parametrize("inherit", [False, True])
def test_drain_signal_policy_absorbs_never_forwards_and_restores(monkeypatch, inherit):
    handlers, events = {}, []

    def install(signum, handler):
        previous = handlers.get(signum, signal.SIG_DFL)
        handlers[signum] = handler
        events.append((signum, handler))
        return previous

    monkeypatch.setattr(m.signal, "signal", install)
    with m._drain_signals(inherit=inherit):
        for signum in m._DRAIN_SIGNALS:
            if inherit:
                assert handlers[signum] == signal.SIG_IGN
            else:
                handlers[signum](signum, None)  # No os.kill / Popen.send_signal permitted.
    assert set(handlers.values()) == {signal.SIG_DFL}
    assert [s for s, _ in events[:3]] == list(m._DRAIN_SIGNALS)


@pytest.mark.parametrize("status,expected", [(0, 0), (7 << 8, 7), (15, 143)])
def test_pid1_drains_orphans_after_primary_exit_without_signalling(monkeypatch, status, expected):
    events = []
    monkeypatch.setattr(m.os, "getpid", lambda: 1)
    monkeypatch.setattr(m.os, "fork", lambda: 2)
    monkeypatch.setattr(m.os, "close", lambda fd: events.append(("close", fd)))
    monkeypatch.setattr(m.signal, "signal", lambda *a: signal.SIG_DFL)
    waits = iter([InterruptedError(), (2, status), (4, 0), (3, 0), ChildProcessError()])

    def wait(*args):
        events.append(("wait", *args))
        item = next(waits)
        if isinstance(item, BaseException):
            raise item
        return item

    monkeypatch.setattr(m.os, "waitpid", wait)
    assert m._run_pid1(spec(), config()) == expected
    assert events[:2] == [("close", 0), ("close", 1)]
    assert events[2:] == [("wait", -1, 0)] * 5


def test_worker_resets_signals_and_cannot_fall_back_into_pid1(monkeypatch):
    events = []
    monkeypatch.setattr(m.os, "getpid", lambda: 1)
    monkeypatch.setattr(m.os, "fork", lambda: 0)
    monkeypatch.setattr(m.signal, "signal", lambda *a: events.append(("signal", *a)))
    monkeypatch.setattr(m, "_close_fds", lambda: events.append(("close_fds",)))
    monkeypatch.setattr(m, "_exec", Mock(side_effect=OSError("synthetic exec failure")))
    monkeypatch.setattr(m.os, "_exit", Mock(side_effect=SystemExit(1)))
    with pytest.raises(SystemExit):
        m._run_pid1(spec(), config())
    assert events[0] == ("signal", signal.SIGCHLD, signal.SIG_DFL)
    assert events[4:7] == [("signal", s, signal.SIG_DFL) for s in m._DRAIN_SIGNALS]
    assert events[7] == ("close_fds",)
    m.os._exit.assert_called_once_with(1)


@pytest.mark.parametrize("bad", ["user", "mnt", "pid", "pending", "not_pid1", "outer_parent"])
def test_child_requires_distinct_actual_namespaces_before_reading_config(monkeypatch, bad):
    old = {"user": (4, 10), "mnt": (4, 11), "pid": (4, 12)}

    def namespace(name):
        if name == "pid_for_children":
            return (4, 800 if bad == "pending" else 112)
        return old[name] if name == bad else (4, old[name][1] + 100)

    monkeypatch.setattr(m, "_namespace", namespace)
    monkeypatch.setattr(m.os, "getpid", lambda: 4 if bad == "not_pid1" else 1)
    monkeypatch.setattr(m.os, "getppid", lambda: 99 if bad == "outer_parent" else 0)
    read = Mock(side_effect=AssertionError("must not read assembly"))
    monkeypatch.setattr(m, "_protected_bytes", read)
    with pytest.raises(ValueError):
        m._child(
            [
                "/srv/assembly.json",
                "a" * 64,
                "/tmp/ear-mapped-test",
                "4",
                "10",
                "4",
                "11",
                "4",
                "12",
                "recording",
                "alice",
            ]
        )
    read.assert_not_called()


def test_child_setup_drop_verify_and_reap_order(monkeypatch):
    events = []
    monkeypatch.setattr(m.os, "umask", Mock())
    monkeypatch.setattr(
        m,
        "_namespace",
        lambda n: (4, {"user": 110, "mnt": 111, "pid": 112, "pid_for_children": 112}[n]),
    )
    monkeypatch.setattr(m.os, "getpid", lambda: 1)
    monkeypatch.setattr(m.os, "getppid", lambda: 0)
    monkeypatch.setattr(m.os, "getresuid", lambda: (0,) * 3)
    monkeypatch.setattr(m.os, "getresgid", lambda: (0,) * 3)
    monkeypatch.setattr(m, "_check_maps", lambda: events.append("maps"))
    monkeypatch.setattr(m, "_protected_bytes", lambda *a, **k: blob())
    monkeypatch.setattr(m, "_check_network", lambda *a: events.append("net"))

    @contextmanager
    def opened(*a, **k):
        yield 10

    monkeypatch.setattr(m, "_open_chain", opened)
    monkeypatch.setattr(m.os, "fstat", lambda fd: SimpleNamespace(st_uid=0, st_mode=0o700))
    monkeypatch.setattr(m.os, "listdir", lambda p: [])
    monkeypatch.setattr(m, "_close_fds", lambda: events.append("close"))
    monkeypatch.setattr(m, "Linux", FakeLinux)
    monkeypatch.setattr(m.Path, "read_text", lambda *a, **k: "40")
    for name in ("_assemble", "_drop", "check_posture"):
        monkeypatch.setattr(m, name, lambda *a, n=name: events.append(n))
    monkeypatch.setattr(m, "_run_pid1", lambda *a: events.append("reap") or 7)
    assert (
        m._child(
            [
                "/srv/assembly.json",
                hashlib.sha256(blob()).hexdigest(),
                "/tmp/ear-mapped-test",
                "4",
                "10",
                "4",
                "11",
                "4",
                "12",
                "recording",
                "alice",
            ]
        )
        == 7
    )
    assert events == [
        "maps",
        "net",
        "close",
        "_assemble",
        "_drop",
        "check_posture",
        "close",
        "reap",
    ]


@pytest.mark.parametrize(
    "flags,ro,valid",
    [
        (os.ST_NOSUID | os.ST_NODEV | os.ST_NOEXEC, False, True),
        (os.ST_NOSUID | os.ST_NODEV | os.ST_NOEXEC | os.ST_RDONLY, True, True),
        (os.ST_NOSUID | os.ST_NODEV | os.ST_NOEXEC, True, False),
        (os.ST_RDONLY, True, False),
    ],
)
def test_bind_mount_proof_uses_real_statvfs_api(monkeypatch, flags, ro, valid):
    monkeypatch.setattr(m, "Path", type("MountPath", (type(Path()),), {}))
    monkeypatch.setattr(m.Path, "stat", lambda *a, **k: info(pin(), mapped=True))
    monkeypatch.setattr(m.os, "statvfs", lambda p: SimpleNamespace(f_flag=flags))
    if valid:
        m._check_mounted(m.Path("/ear-c32/spool"), pin(), read_only=ro)
    else:
        with pytest.raises(ValueError):
            m._check_mounted(m.Path("/ear-c32/spool"), pin(), read_only=ro)


def test_exec_uses_only_fixed_assembly_code_and_environment(monkeypatch):
    execute = Mock(side_effect=OSError("synthetic execve boundary"))
    monkeypatch.setattr(m.os, "execve", execute)
    with pytest.raises(OSError):
        m._exec(spec(), config())
    path, argv, env = execute.call_args.args
    assert path == "/usr/bin/python3"
    assert argv == (path, "-I", "-B", "-c", m._BOOT, "/opt/ear-c32/mapped_recording.py", "alice")
    assert env == m._EXEC_ENV and "PYTHONPATH" not in env
    compile(m._PROBE_CODE, "synthetic-probe", "exec")


def test_fd_close_errors_are_fail_closed(monkeypatch):
    monkeypatch.setattr(m.os, "listdir", lambda p: ["4"])
    monkeypatch.setattr(m.os, "close", Mock(side_effect=OSError(5, "synthetic I/O")))
    with pytest.raises(OSError):
        m._close_fds()


def test_parent_wait_is_signal_safe_and_has_no_kill_or_deadline(monkeypatch, tmp_path):
    events, handlers = [], {}
    monkeypatch.setattr(m.os, "getresuid", lambda: (1000,) * 3)
    monkeypatch.setattr(m.os, "getresgid", lambda: (1000,) * 3)
    monkeypatch.setattr(m.os, "umask", Mock())
    monkeypatch.setattr(m.os, "environ", {"UNTRUSTED": "discarded"})
    monkeypatch.setattr(m.resource, "setrlimit", Mock())
    for name in ("_close_fds", "_stdio", "_check_host_code", "_check_network"):
        monkeypatch.setattr(m, name, Mock())
    monkeypatch.setattr(m, "_protected_bytes", lambda p: blob())
    monkeypatch.setattr(m.os, "fstat", lambda fd: info(pin(90, host=True, immutable=True)))
    monkeypatch.setattr(m, "_namespace", lambda n: (4, {"user": 10, "mnt": 11, "pid": 12}[n]))

    @contextmanager
    def opened(*a, **k):
        yield 40

    @contextmanager
    def stage(**kwargs):
        yield str(tmp_path)
        events.append("cleanup")

    def install(signum, handler):
        before = handlers.get(signum, signal.SIG_DFL)
        handlers[signum] = handler
        return before

    class Child:
        def wait(self):
            assert all(handlers[s] == signal.SIG_IGN for s in m._DRAIN_SIGNALS)
            events.append("wait-all")
            return 7

    def start(argv, **kwargs):
        assert all(handlers[s] == signal.SIG_IGN for s in m._DRAIN_SIGNALS)
        assert "--pid" in argv and "--fork" in argv
        assert kwargs == {"cwd": "/", "env": m._ENV, "close_fds": True}
        events.append("spawn")
        return Child()  # Deliberately no send_signal/kill/terminate/context manager API.

    monkeypatch.setattr(m, "_open_chain", opened)
    monkeypatch.setattr(m.tempfile, "TemporaryDirectory", stage)
    monkeypatch.setattr(m.signal, "signal", install)
    monkeypatch.setattr(m.subprocess, "Popen", start)
    assert m.launch(spec(), assembly=config(), assembly_path="/srv/assembly.json") == 7
    assert events == ["spawn", "wait-all", "cleanup"]
    assert set(handlers.values()) == {signal.SIG_DFL}
    assert m.os.environ == m._ENV


def offline_binds():
    return tuple(
        m.DirectoryBind(
            source,
            target,
            m.InodePin(7, 200 + i, 1000, 1000, stat.S_IFDIR | 0o711),
            True,
        )
        for i, (source, target) in enumerate(m._RECORDING_BINDS)
    )


def recording_spec():
    return spec(entrypoint=m._RECORDING_ENTRYPOINT, binds=(bind(), *offline_binds()))


def test_two_fixed_recording_exceptions_roundtrip_without_new_json_flags():
    s = recording_spec()
    assert m._decode(blob(config(s))) == config(s)
    assert [b.recording_socket for b in s.binds] == [False, True, True]
    assert set(asdict(s.binds[-1])) == {"source", "target", "pin", "read_only"}


@pytest.mark.parametrize("index", [0, 1])
def test_offline_binds_are_exact_host_dirs_ro_only(index):
    b = offline_binds()[index]
    for change in (
        {"source": b.source + "/child"},
        {"source": b.source + "-alias"},
        {"target": b.target + "/child"},
        {"target": b.target + "-alias"},
        {"target": offline_binds()[1 - index].target},
        {"read_only": False},
        {"pin": replace(b.pin, uid=110000)},
        {"pin": replace(b.pin, gid=110000)},
        {"pin": replace(b.pin, mode=stat.S_IFDIR | 0o755)},
        {"pin": replace(b.pin, mode=stat.S_IFDIR | 0o700)},
        {"pin": replace(b.pin, mtime_ns=123)},
        {"pin": pin()},
    ):
        with pytest.raises(ValueError):
            replace(b, **change)
    with pytest.raises(ValueError):
        m.DirectoryBind("/some/host-dir", "/ear-c32/other", b.pin, True)


@pytest.mark.parametrize("operation", sorted(m.OPERATIONS - {"recording"}))
def test_other_operations_cannot_receive_recording_binds(operation):
    with pytest.raises(ValueError):
        replace(recording_spec(), operation=operation)
    if operation == "probe":
        with pytest.raises(ValueError):
            spec("probe", subject=None, entrypoint="@probe", arguments=(), binds=offline_binds())


@pytest.mark.parametrize(
    "changes",
    [
        {"entrypoint": "/opt/ear-c32/mapped_recording.py"},
        {"entrypoint": "/opt/ear-c32/unreviewed.py"},
        {"subject": None},
        {"subject": "bob"},
        {"arguments": ("bob",)},
        {"arguments": ("alice", "--probe")},
        {"extra_argv": ("--probe",)},
        {"binds": (bind(),)},
        {"binds": (bind(), offline_binds()[0])},
        {"binds": (offline_binds()[0], offline_binds()[0])},
    ],
)
def test_recording_binds_need_complete_pair_fixed_runner_and_exact_subject(changes):
    with pytest.raises(ValueError):
        replace(recording_spec(), **changes)


@pytest.mark.parametrize("bad", [None, "pin", "socket", "nested"])
def test_host_offline_source_never_switches_fsuid_and_pins_before_bind(monkeypatch, bad):
    linux = FakeLinux()
    b = offline_binds()[0]
    events = []

    @contextmanager
    def opened(path, **kwargs):
        assert path == b.source and kwargs == {"protected": True, "mapped": True}
        assert linux.uid == linux.gid == 0
        events.append("open")
        try:
            yield 40
        finally:
            events.append("close")

    def check(name, value):
        assert linux.uid == linux.gid == 0
        events.append(name)
        if bad == name:
            raise ValueError("synthetic refusal")

    monkeypatch.setattr(m, "_open_chain", opened)
    monkeypatch.setattr(
        m.os,
        "fstat",
        lambda fd: info(b.pin, mapped=True, st_ino=999 if bad == "pin" else b.pin.ino),
    )
    monkeypatch.setattr(m, "_no_nested_mounts", lambda path: check("nested", path))
    monkeypatch.setattr(m, "_check_recording_socket", lambda fd: check("socket", fd))
    if bad:
        with pytest.raises(ValueError), m._open_mapped_source(linux, b):
            pytest.fail("unsafe host source accepted")
    else:
        with m._open_mapped_source(linux, b) as fd:
            assert fd == 40 and linux.uid == linux.gid == 0
        assert events == ["open", "nested", "socket", "close"]
    assert events[-1] == "close" and not linux.events


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"st_uid": 10001},
        {"st_gid": 10001},
        {"st_mode": stat.S_IFSOCK | 0o600},
        {"st_mode": stat.S_IFREG | 0o622},
        {"st_mode": stat.S_IFLNK | 0o777},
        {"st_nlink": 2},
    ],
)
def test_recording_socket_is_exact_ns0_0622_without_following_symlinks(monkeypatch, changes):
    fields = dict(st_uid=0, st_gid=0, st_mode=stat.S_IFSOCK | 0o622, st_nlink=1)
    get = Mock(return_value=SimpleNamespace(**(fields | changes)))
    monkeypatch.setattr(m.os, "stat", get)
    if changes:
        with pytest.raises(ValueError):
            m._check_recording_socket(40)
    else:
        m._check_recording_socket(40)
    get.assert_called_once_with("execution.sock", dir_fd=40, follow_symlinks=False)


@pytest.mark.parametrize("suffix", ["", "/execution.sock", "/nested", "-other/child"])
def test_no_nested_recording_mounts_including_file_mount(monkeypatch, suffix):
    path = m._RECORDING_BINDS[0][0]
    text = f"10 9 7:1 / {path + suffix} rw - tmpfs tmpfs rw\n"
    monkeypatch.setattr(m.Path, "read_text", lambda *a, **k: text)
    if suffix.startswith("/"):
        with pytest.raises(ValueError):
            m._no_nested_mounts(path)
    else:
        m._no_nested_mounts(path)


def test_malformed_mountinfo_is_not_absence_of_nested_mount(monkeypatch):
    monkeypatch.setattr(m.Path, "read_text", lambda *a, **k: "malformed\n")
    with pytest.raises(ValueError):
        m._no_nested_mounts(m._RECORDING_BINDS[0][0])


@pytest.mark.parametrize("daemon", ["/run", "/var/run/docker.sock", "/run/user/1000"])
def test_recording_postdrop_exception_does_not_expose_host_or_daemon(monkeypatch, daemon):
    posture(monkeypatch)
    monkeypatch.setattr(m, "_no_nested_mounts", Mock())
    monkeypatch.setattr(m, "_check_recording_socket", Mock())
    current = None

    @contextmanager
    def opened(path):
        nonlocal current
        current = next(b for b in offline_binds() if b.target == path)
        yield 40

    monkeypatch.setattr(m, "_open_chain", opened)
    monkeypatch.setattr(m.os, "fstat", lambda fd: info(current.pin, mapped=True))
    m.check_posture(recording_spec())
    assert m._check_recording_socket.call_count == 2
    monkeypatch.setattr(m.os.path, "lexists", lambda path: path == daemon)
    with pytest.raises(ValueError):
        m.check_posture(recording_spec())


_NATIVE_PROBE = r"""
#define _GNU_SOURCE
#include <assert.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <time.h>
#include <unistd.h>
int main(int argc, char **argv) {
    char actual[64], expected[64], path[128];
    struct stat before, after;
    assert(getpid() > 1 && getuid() == 10001 && getgid() == 10001);
    snprintf(expected, sizeof(expected), "%d", getpid());
    ssize_t n = readlink("/proc/self", actual, sizeof(actual)-1);
    assert(n > 0); actual[n] = 0; assert(!strcmp(actual, expected));
    int fd = open("/ear-c32/spool", O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    assert(fd >= 0 && fstat(fd, &before) == 0);
    snprintf(path, sizeof(path), "/proc/self/fd/%d", fd);
    assert(stat(path, &after) == 0);
    assert(before.st_dev == after.st_dev && before.st_ino == after.st_ino);
    int copy = open(path, O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    assert(copy >= 0); close(copy); close(fd);
    assert(access("/proc/sys", F_OK) != 0);
    assert(access("/home", F_OK) != 0 && access("/run", F_OK) != 0);
    DIR *fds = opendir("/proc/self/fd"); assert(fds);
    struct dirent *entry;
    while ((entry = readdir(fds))) {
        if (entry->d_name[0] == '.') continue;
        int visible = atoi(entry->d_name);
        assert(visible <= 2 || visible == dirfd(fds));
    }
    closedir(fds);
    if (argc > 1 && !strcmp(argv[1], "drain")) {
        struct timespec delay = {.tv_sec=0, .tv_nsec=200000000};
        while (nanosleep(&delay, &delay) && errno == EINTR) {}
        int done = open("/ear-c32/spool/native-drained", O_WRONLY | O_CREAT | O_EXCL, 0600);
        assert(done >= 0 && write(done, "drained", 7) == 7); close(done);
    } else {
        puts("native-ok"); fflush(stdout);
    }
    return 0;
}
"""


def _kernel_worker(namespace, host_base, Journal, PrivateSettingsFile, production_exec):
    """Runs in-memory Python after chroot; native code additionally crosses exec."""
    import sqlite3
    import subprocess
    import traceback

    try:
        pid = os.getpid()
        assert pid > 1
        assert m._namespace("pid") == namespace["pid"]
        assert m._namespace("net") == namespace["net"]
        m._check_maps()
        assert os.readlink("/proc/self") == str(pid)
        assert set(n for n in os.listdir("/proc") if n.isdecimal()) == {"1", str(pid)}
        # PID 1 is non-dumpable. Root/cwd were proved equal before fork; they are
        # now either inaccessible or still resolve only to this chroot.
        for path in ("/proc/1/root", "/proc/1/cwd"):
            try:
                target = os.stat(path)
            except PermissionError:
                pass
            else:
                assert (target.st_dev, target.st_ino) == (os.stat("/").st_dev, os.stat("/").st_ino)
        assert not os.path.exists(host_base)
        assert not os.path.exists("/proc/1/root" + host_base)
        fields = m._status()
        assert fields["NSpid"].split() == [str(pid)]
        assert fields["NoNewPrivs"].strip() == "1"
        assert all(
            int(fields[k], 16) == 0 for k in ("CapEff", "CapPrm", "CapBnd", "CapAmb", "CapInh")
        )
        for n in os.listdir("/proc/self/fd"):
            if int(n) > 2:
                try:
                    os.fstat(int(n))
                except OSError:
                    pass
                else:
                    raise AssertionError("inherited outside FD")
        store = PrivateSettingsFile(
            Path("/ear-c32/spool/settings.json"),
            4096,
            "synthetic_unavailable",
            trusted_parents=True,
        )
        with store.locked(write=True) as directory:
            store.write(directory, b'{"synthetic":true}')
            assert store.read(directory) == b'{"synthetic":true}'
            with sqlite3.connect(f"/proc/self/fd/{directory}/settings.sqlite3") as db:
                assert db.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
                db.execute("CREATE TABLE synthetic (id INTEGER)")
                db.execute("INSERT INTO synthetic VALUES (1)")
                db.commit()
                assert db.execute("SELECT id FROM synthetic").fetchall() == [(1,)]
        journal = Journal("/ear-c32/spool/journal.sqlite3")
        journal.close()  # Stock code, no calls/models/HTTP/providers/daemon.
        native = subprocess.run(["/opt/native-probe"], check=True, capture_output=True)
        assert native.stdout == b"native-ok\n"
        # A separate native exec uses the production _exec path too.
        child = os.fork()
        if child == 0:
            production_exec(
                spec("probe", subject=None, entrypoint="@probe", arguments=(), binds=()),
                replace(config(), runtime_python="/opt/native-probe"),
            )
        assert os.waitpid(child, 0) == (child, 0)
        for signum in m._DRAIN_SIGNALS:
            os.kill(1, signum)  # Synthetic PID 1 only; never signal any workload.
        print("ready", flush=True)
        assert input() == "finish"
        # Primary exits BEFORE its native child. PID 1 must wait for the marker.
        child = os.fork()
        if child == 0:
            os.execve("/opt/native-probe", ("/opt/native-probe", "drain"), dict(m._EXEC_ENV))
        os._exit(7)
    except BaseException:
        traceback.print_exc()
        os._exit(1)


def _kernel_fixture_main(base_text, old_text):
    def no_network(event, args):
        if event in {"socket.__new__", "socket.connect", "socket.bind"}:
            raise AssertionError("kernel fixture must not create/connect/bind any socket")

    sys.addaudithook(no_network)
    import fcntl
    import sqlite3  # Load extension/DSO before chroot; do not bind host libraries.
    import subprocess

    base = Path(base_text)
    assert base.parent == Path("/tmp") and base.name.startswith("ear-c32-launcher-fixture-")
    assert not list(base.iterdir())
    linux = m.Linux()
    mapped = base / "host-control/mapped"
    from ear_api.private_settings import PrivateSettingsFile
    from ear_llm_gateway.journal import Journal

    assert sqlite3.sqlite_version
    old = {k: tuple(v) for k, v in json.loads(old_text).items()}
    current = {k: m._namespace(k) for k in ("user", "mnt", "pid", "net")}
    assert all(current[k] != old[k] for k in ("user", "mnt", "pid"))
    assert current["net"] == old["net"]
    assert os.getpid() == 1 and os.getppid() == 0
    m._check_maps()
    os.umask(0o077)
    # All file bytes/ownership live in this disposable private tmpfs, not in
    # host /tmp's quota or any persistent mapped root. Host sees an empty dir.
    linux.mount(None, "/", None, m._MS_REC | m._MS_PRIVATE)
    linux.mount(
        "tmpfs", base_text, "tmpfs", m._MS_NOSUID | m._MS_NODEV, "mode=0700,size=16m,nr_inodes=1024"
    )
    rootfs = base / "rootfs"
    rootfs.mkdir(mode=0o755)
    rootfs.chmod(0o755)
    for name in ("usr", "opt", "etc"):
        (rootfs / name).mkdir(mode=0o755)
        (rootfs / name).chmod(0o755)
    (base / "stage").mkdir(mode=0o700)
    source = base / "probe.c"
    source.write_text(_NATIVE_PROBE)
    result = subprocess.run(
        ["cc", "-static", "-O2", "-x", "c", str(source), "-o", str(rootfs / "opt/native-probe")],
        capture_output=True,
        env={**m._ENV, "TMPDIR": base_text},
    )
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    (rootfs / "opt/native-probe").chmod(0o755)
    # Construct mapped-owned 0700 descendants behind a host-owned 0700 control.
    (mapped / "alice/spool").mkdir(parents=True, mode=0o700)
    with m._open_chain(str(mapped / "alice/spool")) as fd:
        for path in (mapped / "alice/spool", mapped / "alice", mapped):
            path.chmod(0o700)
            os.chown(path, 10001, 10001)
        p = replace(m.InodePin.capture(os.fstat(fd)), uid=110000, gid=110000)
    (base / "host-control/sentinel").write_text("synthetic host control")
    b = m.DirectoryBind(str(mapped / "alice/spool"), "/ear-c32/spool", p, False)
    rootfs = base / "rootfs"
    root_pin = replace(m.InodePin.capture(rootfs.stat(), immutable=True), uid=1000, gid=1000)
    c = replace(
        config(spec(binds=(b,))),
        rootfs=str(rootfs),
        rootfs_pin=root_pin,
        network_dev=current["net"][0],
        network_ino=current["net"][1],
    )
    # Deliberately leak an old-root FD ABOVE a lowered RLIMIT_NOFILE. Assembly
    # must close it before PID 1 forks, not merely hope it closes on worker exec.
    fd = os.open("/", os.O_PATH | os.O_DIRECTORY)
    outside = fcntl.fcntl(fd, fcntl.F_DUPFD, 8192)
    os.close(fd)
    assert outside >= 8192
    _, hard = m.resource.getrlimit(m.resource.RLIMIT_NOFILE)
    m.resource.setrlimit(m.resource.RLIMIT_NOFILE, (1024, hard))
    last = int(Path("/proc/sys/kernel/cap_last_cap").read_text())
    original_open = m._open_chain

    @contextmanager
    def fixture_open(path, **kwargs):
        # /tmp is intentionally not a valid production protected ancestor. This
        # fixture bypasses ONLY that rootfs trust check, not any isolation code.
        if path == str(rootfs):
            kwargs["protected"] = False
        with original_open(path, **kwargs) as fd:
            yield fd

    m._open_chain = fixture_open
    m._assemble(linux, c, c.launches[0], str(base / "stage"))
    assert m._namespace("pid") == current["pid"]
    m._drop(linux, last)
    m.check_posture(c.launches[0])
    production_exec = m._exec
    m._exec = lambda *args: _kernel_worker(
        current, base_text, Journal, PrivateSettingsFile, production_exec
    )
    code = m._run_pid1(c.launches[0], c)
    assert code == 7
    assert Path("/ear-c32/spool/native-drained").read_bytes() == b"drained"
    return code


@pytest.mark.skipif(
    sys.platform != "linux" or os.environ.get("EAR_C32_TEST_LAUNCHER_KERNEL") != "1",
    reason="opt-in fresh local kernel fixture; no live roots/services/network/GPU",
)
def test_opt_in_fresh_kernel_fixture():
    import shutil
    import subprocess
    import tempfile

    assert os.getresuid() == (1000,) * 3 and os.getresgid() == (1000,) * 3
    if shutil.which("cc") is None:
        pytest.skip("fresh static native probe requires a local C compiler (no install)")
    with tempfile.TemporaryDirectory(prefix="ear-c32-launcher-fixture-", dir="/tmp") as text:
        base = Path(text)
        old = {k: m._namespace(k) for k in ("user", "mnt", "pid", "net")}
        command = m._unshare_command(
            config(),
            "/synthetic/unused.json",
            "a" * 64,
            str(base / "stage"),
            old["user"],
            old["mnt"],
            old["pid"],
            spec(),
        )
        prefix = command[: command.index("--") + 1]
        helper = (*prefix, sys.executable, "-I", "-B", str(Path(__file__).resolve()))
        child = None
        try:
            with m._drain_signals(inherit=True):
                child = subprocess.Popen(
                    (*helper, "--_kernel", text, json.dumps(old)),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    cwd="/",
                    env=dict(m._ENV),
                    close_fds=True,
                )
            lines = []
            while True:
                line = child.stdout.readline()
                if line in {"ready\n", ""}:
                    break
                lines.append(line)
            if line == "ready\n":
                for signum in m._DRAIN_SIGNALS:
                    child.send_signal(signum)  # unshare parent only; must NOT kill PID 1.
                out, err = child.communicate("finish\n")
            else:
                out, err = child.communicate()
            assert child.returncode == 7, "".join(lines) + out + err
            assert "native-ok\n" in lines
        finally:
            if child is not None and child.poll() is None:
                child.communicate("finish\n")  # Fixture drain, NEVER kill/kill-child.


@pytest.mark.parametrize("control", [b"stop\n", b""])
def test_real_reaper_preserves_private_gateway_pipe_and_absorbs_term(control):
    import selectors

    worker = (
        "import os; os.write(1,b'ready\\n'); "
        f"data=os.read(0,6); assert data == {control!r}; "
        f"os.write(1, {m.GATEWAY_STOPPED!r}); raise SystemExit(0)"
    )
    reaper = """
import os, sys
from types import SimpleNamespace
sys.path.insert(0, sys.argv[1])
import octopus_mapped_launcher as launcher
launcher.os = SimpleNamespace(**vars(os))
launcher.os.getpid = lambda: 1  # No namespace/mapping claim in this local process test.
def execute(*args):
    os.execve(sys.executable, (sys.executable, "-I", "-B", "-c", sys.argv[2]), {})
launcher._exec = execute
raise SystemExit(launcher._run_pid1(None, None))
"""
    child = REAL_POPEN(
        (sys.executable, "-I", "-B", "-c", reaper, str(HERE), worker),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env={},
        bufsize=0,
    )
    assert child.stdin is not None and child.stdout is not None and child.stderr is not None
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(child.stdout, selectors.EVENT_READ)
            assert selector.select(5)
            assert child.stdout.readline(64) == b"ready\n"
        os.kill(child.pid, signal.SIGTERM)  # This reaper only, never work/group.
        if control:
            child.stdin.write(control)
        child.stdin.close()
        assert child.wait(timeout=5) == 0
        assert child.stdout.read() == m.GATEWAY_STOPPED
        assert child.stderr.read() == b""
    finally:
        child.stdin.close()
        child.wait(timeout=5)  # Assertion deadline, no kill fallback.
        child.stdout.close()
        child.stderr.close()


if __name__ == "__main__":
    assert len(sys.argv) == 4 and sys.argv[1] == "--_kernel"
    raise SystemExit(_kernel_fixture_main(sys.argv[2], sys.argv[3]))


def test_unverified_network_is_loadable_hold_not_launch_permission(monkeypatch):
    held = replace(config(), trusted_network_no_docker=False)
    assert m._decode(json.dumps(asdict(held)).encode()) == held
    inspected = Mock(side_effect=AssertionError("must fail before namespace access"))
    monkeypatch.setattr(m, "_namespace", inspected)
    with pytest.raises(ValueError, match="mapped launcher unavailable"):
        m._check_network(held)
    inspected.assert_not_called()

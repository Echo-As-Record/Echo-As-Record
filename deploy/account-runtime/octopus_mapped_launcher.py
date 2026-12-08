#!/usr/bin/env python3
"""Trusted host-launched C32 runner. No HTTP, Docker, deployment or discovery API.

Public interface: load_assembly(path), build_argv(path, operation, subject=None,
extra_argv=()), validate_argv(argv, path, ...), launch(spec, *, assembly, assembly_path).
The CLI is python -I -B THIS_FILE --assembly PROTECTED_JSON OP [SUBJECT] [EXTRA...].
All selectors must exactly match one registered LaunchSpec. Arguments, paths and
code come from that protected assembly, NEVER from a request. Stdin/stdout are
private pipes owned by the host backend; credentials belong in those pipes or
mapped protected files, not argv/env. launch waits synchronously without killing
or detaching work. A lost launcher is NOT proof its descendants stopped.

Rootfs contract (explicit trusted_rootfs_immutable=True): a reviewed, host-1000
owned, recursively non-writable-to-mapped-IDs bundle; no concurrent mutation,
ACL grants, hostile symlinks, devices, sockets, credentials or unreviewed code.
Its real usr/, opt/, etc/ directories form a normalized rootfs (lib*, bin and
sbin are synthesized usr links). The top inode/metadata pin is NOT a recursive
content digest. All runtime dependencies and fixed Python scripts are installed
in that bundle. Runtime Python must work without host paths or PYTHONPATH.

Network contract (trusted_network_no_docker=True): operator OS policy excludes
ALL Docker TCP endpoints and unauthorized egress in the retained real host
netns. We additionally refuse listeners on 2375/2376, but cannot identify a
Docker daemon at an arbitrary address/port without contacting it. No daemon is
contacted. These are trusted same-DAC processes, not a hostile-code sandbox.

A fresh PID namespace owns a new read-only procfs (subset=pid, Linux >= 5.8),
mounted by its PID 1 AFTER unshare --pid --fork, never a host proc projection.
Native descendants have their own dynamic /proc/self/fd. PID 1 chroots and closes
all outside FDs before dropping privilege and forking work; /proc/1/root is the
same chroot. The retained host netns is intentional, not network isolation.

TERM/INT/HUP at the launcher/reaper are absorbed, NEVER forwarded to work. Stop
and pre-admission vetoes belong in the existing trusted protocol. Gateway stop
travels unchanged over private stdin to the actual worker, not as a PID-1 signal;
its stdout confirmation follows writer/journal close. The parent still joins
PID 1 and all descendants before returning. PID 1 reaps
ALL descendants, even if the direct worker exits first; no kill-child, PDEATHSIG,
kill deadline or detach. An external SIGKILL of PID 1 still kills its namespace;
no launcher can promise drain under that kernel-enforced failure.

UID/GID maps are fixed: 0 1000 1; 1 100000 65536. Target 10001 == host 110000.
Requires util-linux unshare with privileged newuidmap/newgidmap and setgroups
allow. We fail closed if groups cannot actually be cleared. No fallback mapping.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import resource
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, fields
from pathlib import Path
from typing import NoReturn

# The existing anonymous stdio pipes are capabilities, not public RPC. Only the
# fixed Gateway entrypoint consumes this one-command protocol. No PID, signal,
# argv, path or process selector is accepted. Recording keeps its own protocol.
GATEWAY_STOP = b"stop\n"
GATEWAY_STOPPED = b'{"status":"stopped"}\n'

HOST_ID = 1000
MAPPED_ID = 10001
MAPPED_HOST_ID = 110000
ID_MAP = ((0, 1000, 1), (1, 100000, 65536))
_RECORDING_ENTRYPOINT = "/opt/ear-c32/octopus_mapped_recording.py"
_RECORDING_BINDS = (
    ("/run/user/1000/ear-native-recording/d", "/ear-c32/offline-decode"),
    ("/run/user/1000/ear-native-recording/r", "/ear-c32/offline-recognize"),
)
OPERATIONS = frozenset(
    {
        "directory",
        "layout",
        "probe",
        "unclaimed",
        "recording",
        "gateway",
        "service_prepare",
        "service_verify",
        "retained_probe",
    }
)
_PATH = re.compile(r"/[A-Za-z0-9_./-]+")
_SUBJECT = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_MAX_ASSEMBLY = 256 * 1024
_ERROR = "mapped launcher unavailable"
_DRAIN_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
_ROOTFS_DIRS = ("usr", "opt", "etc")
_ENV = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"}
_EXEC_ENV = {**_ENV, "HOME": "/nonexistent", "TMPDIR": "/tmp"}
_MS_RDONLY, _MS_NOSUID, _MS_NODEV, _MS_NOEXEC = 1, 2, 4, 8
_MS_REMOUNT, _MS_BIND, _MS_REC, _MS_PRIVATE = 32, 4096, 16384, 1 << 18
_SAFE_MOUNT = _MS_NOSUID | _MS_NODEV | _MS_NOEXEC
_BOOT = (
    'import runpy,sys; sys.path.insert(0,"/opt/ear-c32"); '
    'p=sys.argv.pop(1); runpy.run_path(p,run_name="__main__")'
)


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError(_ERROR)


def _path(value: object) -> str:
    _require(type(value) is str)
    assert isinstance(value, str)
    _require(bool(_PATH.fullmatch(value)) and str(Path(value)) == value and value != "/")
    _require(all(p not in {".", ".."} for p in value.split("/")[1:]))
    return value


def _argv(value: object) -> None:
    _require(type(value) is tuple and len(value) <= 64)
    assert isinstance(value, tuple)
    _require(
        all(
            type(a) is str
            and 0 < len(a) <= 4096
            and not any(ord(c) < 32 or ord(c) == 127 for c in a)
            for a in value
        )
    )


def _under(path: str, parent: str) -> bool:
    return path == parent or path.startswith(parent + "/")


@dataclass(frozen=True, slots=True)
class InodePin:
    dev: int
    ino: int
    uid: int
    gid: int
    mode: int  # Full st_mode, including file type.
    mtime_ns: int | None = None
    ctime_ns: int | None = None
    size: int | None = None

    def __post_init__(self) -> None:
        for name in ("dev", "ino", "uid", "gid", "mode"):
            v = getattr(self, name)
            _require(type(v) is int and v >= 0)
        _require(self.ino > 0 and stat.S_ISDIR(self.mode))
        for name in ("mtime_ns", "ctime_ns", "size"):
            v = getattr(self, name)
            _require(v is None or (type(v) is int and v >= 0))

    @classmethod
    def capture(cls, info: os.stat_result, *, immutable: bool = False) -> InodePin:
        return cls(
            info.st_dev,
            info.st_ino,
            info.st_uid,
            info.st_gid,
            info.st_mode,
            info.st_mtime_ns if immutable else None,
            info.st_ctime_ns if immutable else None,
            info.st_size if immutable else None,
        )

    def check(self, info: os.stat_result, *, mapped: bool = False) -> None:
        def translate(n: int) -> int:
            if not mapped:
                return n
            if n == HOST_ID:
                return 0
            if 100000 <= n < 165536:
                return n - 99999
            return 65534

        _require(
            (info.st_dev, info.st_ino, info.st_uid, info.st_gid, info.st_mode)
            == (self.dev, self.ino, translate(self.uid), translate(self.gid), self.mode)
        )
        for field, attr in (
            ("mtime_ns", "st_mtime_ns"),
            ("ctime_ns", "st_ctime_ns"),
            ("size", "st_size"),
        ):
            v = getattr(self, field)
            _require(v is None or v == getattr(info, attr))


@dataclass(frozen=True, slots=True)
class DirectoryBind:
    source: str
    target: str
    pin: InodePin
    read_only: bool

    def __post_init__(self) -> None:
        _path(self.source)
        _path(self.target)
        _require(self.target.startswith("/ear-c32/") and type(self.pin) is InodePin)
        _require(type(self.read_only) is bool)
        reserved = self.source in {s for s, _ in _RECORDING_BINDS} or self.target in {
            t for _, t in _RECORDING_BINDS
        }
        if reserved:
            _require(self.recording_socket and self.read_only)
            expected = (HOST_ID, HOST_ID, 0o711)
        elif self.storage_socket:
            _require(self.read_only)
            expected = (HOST_ID, HOST_ID, 0o710)
        else:
            expected = (MAPPED_HOST_ID, MAPPED_HOST_ID, 0o700)
        _require((self.pin.uid, self.pin.gid, stat.S_IMODE(self.pin.mode)) == expected)
        # Mutable directories pin identity/ownership/mode, not append/rename timestamps.
        _require(self.pin.mtime_ns is self.pin.ctime_ns is self.pin.size is None)

    @property
    def storage_socket(self) -> bool:
        return self.target == "/ear-c32/storage-sockets"

    @property
    def recording_socket(self) -> bool:
        # A computed type, never an assembly-supplied privilege flag.
        return (self.source, self.target) in _RECORDING_BINDS


# This is a closed deployment-role table, NOT a host-path escape for DirectoryBind.
# Changing a source requires a reviewed release, never an HTTP/user setting. Pins
# are supplied only by the protected assembly; facts are evidence, not authority.
_VOLUMES = "/home/aytony/.local/state/ear-octopus-parallel/docker-data/volumes/"
_NATIVE_ROOT = "/run/user/1000/ear-native-recording"
_RETAINED_PATHS = {
    "/private/worker.json": (
        _VOLUMES + "ear-rpub-watchretrykkleys77-config/_data/worker.json",
        110000,
        0o600,
        True,
    ),
    "/recording-spool/intake": (
        _VOLUMES + "ear-octopus-parallel_recording_trial_spool/_data/intake",
        110000,
        0o700,
        False,
    ),
    "/recording-policy": (_NATIVE_ROOT + "/p", 1000, 0o711, True),
    "/d": (_NATIVE_ROOT + "/d", 1000, 0o711, True),
    "/r": (_NATIVE_ROOT + "/r", 1000, 0o711, True),
    "/private/config.json": (
        _VOLUMES + "ear-octopus-parallel_extraction_configs/_data/config.json",
        110000,
        0o600,
        True,
    ),
    "/state": (_VOLUMES + "ear-octopus-parallel_extraction_state/_data", 110000, 0o700, False),
}
_RETAINED_ROLES = {
    "recording": frozenset(
        {"/private/worker.json", "/recording-spool/intake", "/recording-policy", "/d", "/r"}
    ),
    "extraction": frozenset({"/private/config.json", "/state"}),
}
_RETAINED_AUTHORITY = frozenset(
    {
        "/ear-c32/api-config",
        "/ear-c32/existing",
        "/ear-c32/directory",
        "/ear-c32/policy",
    }
)


@dataclass(frozen=True, slots=True)
class FilePin(InodePin):
    """Retained immutable config inode, including size and mutation timestamps."""

    def __post_init__(self) -> None:
        for name in ("dev", "ino", "uid", "gid", "mode", "mtime_ns", "ctime_ns", "size"):
            value = getattr(self, name)
            _require(type(value) is int and value >= 0)
        _require(
            self.ino > 0 and stat.S_ISREG(self.mode) and self.size is not None and self.size > 0
        )


@dataclass(frozen=True, slots=True)
class RetainedBind:
    """Only the seven exact original role paths. Cannot be used by ordinary launches."""

    source: str
    target: str
    pin: InodePin
    read_only: bool

    def __post_init__(self) -> None:
        _path(self.source)
        _path(self.target)
        _require(self.target in _RETAINED_PATHS)
        source, uid, mode, ro = _RETAINED_PATHS[self.target]
        _require(self.source == source and type(self.read_only) is bool and self.read_only == ro)
        file = self.target in {"/private/worker.json", "/private/config.json"}
        _require(type(self.pin) is (FilePin if file else InodePin))
        _require((self.pin.uid, self.pin.gid, stat.S_IMODE(self.pin.mode)) == (uid, uid, mode))
        if not file:
            _require(self.pin.mtime_ns is self.pin.ctime_ns is self.pin.size is None)

    @property
    def storage_socket(self) -> bool:
        return False

    @property
    def recording_socket(self) -> bool:
        return self.target in {"/d", "/r"}


@dataclass(frozen=True, slots=True)
class LaunchSpec:
    operation: str
    subject: str | None
    extra_argv: tuple[str, ...]
    entrypoint: str  # Fixed reviewed /opt/ear-c32/*.py, or @probe / @unclaimed.
    arguments: tuple[str, ...]
    binds: tuple[DirectoryBind | RetainedBind, ...]

    def __post_init__(self) -> None:
        _require(type(self.operation) is str and self.operation in OPERATIONS)
        _require(
            self.subject is None
            or (type(self.subject) is str and bool(_SUBJECT.fullmatch(self.subject)))
        )
        _argv(self.extra_argv)
        _argv(self.arguments)
        if self.operation == "retained_probe":
            _require(
                self.subject is not None and self.extra_argv in (("recording",), ("extraction",))
            )
            _require(self.entrypoint == "@retained-" + self.extra_argv[0] and not self.arguments)
        elif self.entrypoint in {"@probe", "@unclaimed"}:
            _require(self.entrypoint == "@" + self.operation and not self.arguments)
            _require(not self.extra_argv)
            if self.operation == "unclaimed":
                _require(self.subject is not None)
        else:
            _path(self.entrypoint)
            _require(
                self.entrypoint.startswith("/opt/ear-c32/") and self.entrypoint.endswith(".py")
            )
        _require(
            type(self.binds) is tuple
            and len(self.binds) <= 32
            and all(type(b) in {DirectoryBind, RetainedBind} for b in self.binds)
        )
        retained = tuple(b for b in self.binds if type(b) is RetainedBind)
        if self.operation == "retained_probe":
            role = self.extra_argv[0]
            _require({b.target for b in retained} == _RETAINED_ROLES[role])
            authority = tuple(b for b in self.binds if type(b) is DirectoryBind)
            _require({b.target for b in authority} == _RETAINED_AUTHORITY)
            _require(all(b.read_only for b in authority))
            # Do not alias a retained source through a second authority mount.
            for b in retained:
                for a in authority:
                    _require(not _under(b.source, a.source) and not _under(a.source, b.source))
        else:
            _require(not retained)
        storage = tuple(b for b in self.binds if b.storage_socket)
        if storage:
            _require(len(storage) == 1 and self.operation == "layout")
            _require(self.subject is None)
            _require(self.entrypoint == "/opt/ear-c32/mapped_lane_layout.py")
            _require(self.extra_argv == self.arguments)
            _require(
                self.arguments
                in tuple(
                    (op, "/ear-c32/api-config/api.json")
                    for op in ("prepare", "verify", "publish", "purge")
                )
            )
        offline = tuple(b for b in self.binds if type(b) is DirectoryBind and b.recording_socket)
        if offline or self.entrypoint == _RECORDING_ENTRYPOINT:
            _require(
                self.operation == "recording"
                and self.subject is not None
                and not self.extra_argv
                and self.entrypoint == _RECORDING_ENTRYPOINT
                and self.arguments == (self.subject,)
                and len(offline) == 2
                and {(b.source, b.target) for b in offline} == set(_RECORDING_BINDS)
            )
        for i, b in enumerate(self.binds):
            for other in self.binds[:i]:
                _require(not _under(b.target, other.target) and not _under(other.target, b.target))
                _require((b.pin.dev, b.pin.ino) != (other.pin.dev, other.pin.ino))
        if self.entrypoint == "@unclaimed":
            _require({b.target for b in self.binds} == {"/ear-c32/registry", "/ear-c32/resources"})
            _require(all(b.read_only for b in self.binds))


@dataclass(frozen=True, slots=True)
class AssemblyConfig:
    version: int
    host_python: str
    host_script: str
    rootfs: str
    rootfs_pin: InodePin
    runtime_python: str
    network_dev: int
    network_ino: int
    trusted_rootfs_immutable: bool
    trusted_network_no_docker: bool
    launches: tuple[LaunchSpec, ...]

    def __post_init__(self) -> None:
        _require(type(self.version) is int and self.version == 1)
        for p in (self.host_python, self.host_script, self.rootfs, self.runtime_python):
            _path(p)
        _require(self.runtime_python.startswith(("/usr/", "/opt/")))
        _require(type(self.rootfs_pin) is InodePin)
        _require(
            (self.rootfs_pin.uid, self.rootfs_pin.gid, stat.S_IMODE(self.rootfs_pin.mode))
            == (HOST_ID, HOST_ID, 0o755)
        )
        _require(
            all(getattr(self.rootfs_pin, n) is not None for n in ("mtime_ns", "ctime_ns", "size"))
        )
        _require(self.trusted_rootfs_immutable is True)
        # False is a prepared HOLD, never a launch permission. Admission below
        # rejects it before any helper subprocess or namespace setup.
        _require(type(self.trusted_network_no_docker) is bool)
        _require(type(self.network_dev) is int and self.network_dev >= 0)
        _require(type(self.network_ino) is int and self.network_ino > 0)
        _require(
            type(self.launches) is tuple
            and 0 < len(self.launches) <= 1024
            and all(type(s) is LaunchSpec for s in self.launches)
        )
        keys = [(s.operation, s.subject, s.extra_argv) for s in self.launches]
        _require(len(keys) == len(set(keys)))
        roles = [s.extra_argv for s in self.launches if s.operation == "retained_probe"]
        _require(len(roles) == len(set(roles)))  # Never give one retained volume to two subjects.
        for s in self.launches:
            for b in s.binds:
                _require(not _under(b.source, self.rootfs) and not _under(self.rootfs, b.source))

    def select(
        self, operation: str, subject: str | None = None, extra_argv: tuple[str, ...] = ()
    ) -> LaunchSpec:
        _argv(extra_argv)
        for s in self.launches:
            if (s.operation, s.subject, s.extra_argv) == (operation, subject, extra_argv):
                return s
        raise ValueError(_ERROR)


def retained_probe_spec(
    subject: str,
    role: str,
    *,
    pins: dict[str, InodePin],
    authority: tuple[DirectoryBind, ...],
) -> LaunchSpec:
    """Trusted release-registration API; never expose this to user/API requests.

    role is exactly recording or extraction. pins keys are the original target
    paths in _RETAINED_ROLES; values attest the ORIGINAL source inodes, not copies.
    Config files need FilePin.capture(stat, immutable=True); directories need
    InodePin.capture(stat). Capture as the authorized source owner, translate
    namespace IDs to host IDs if needed; do not chown/read through a daemon.
    Source paths, RO/RW and entrypoint are fixed here, never caller selected.

    authority contains the four SAME catalog DirectoryBinds, all RO. Register
    this result alongside (not instead of) the existing seven selectors. Freeze
    the assembly via the existing protected-0600 mechanism. Invoke only via
    ApiView.retained_probe_argv(subject, role) after live API attestation.

    Release prerequisite for recording: use octopus_mapped_offline.install_shims
    in the unpublished rootfs/opt/ear-formal/peer directory; install that module
    and tools/ear_recording_offline.py at rootfs/opt/ear-c32. The assembler creates
    only /d and /r binds and fixed /ear-c32 aliases for that unchanged client.
    No runtime config literal, DNS name or endpoint is rewritten. This probe
    does not take leases, contact peers, launch stock workers or authorize work.
    """
    _require(type(role) is str and role in _RETAINED_ROLES)
    _require(type(pins) is dict and set(pins) == _RETAINED_ROLES[role])
    _require(type(authority) is tuple and all(type(b) is DirectoryBind for b in authority))
    binds = tuple(
        RetainedBind(_RETAINED_PATHS[target][0], target, pins[target], _RETAINED_PATHS[target][3])
        for target in sorted(pins)
    )
    return LaunchSpec(
        "retained_probe", subject, (role,), "@retained-" + role, (), (*binds, *authority)
    )


def _object(value: object, cls: type) -> dict:
    _require(type(value) is dict and set(value) == {f.name for f in fields(cls)})
    assert isinstance(value, dict)
    return value


def _decode(raw: bytes) -> AssemblyConfig:
    def unique(pairs):
        result = {}
        for k, v in pairs:
            _require(k not in result)
            result[k] = v
        return result

    def pin(value):
        return InodePin(**_object(value, InodePin))

    data = dict(_object(json.loads(raw, object_pairs_hook=unique), AssemblyConfig))
    data["rootfs_pin"] = pin(data["rootfs_pin"])
    _require(type(data["launches"]) is list)
    launches = []
    for value in data["launches"]:
        row = dict(_object(value, LaunchSpec))
        for name in ("extra_argv", "arguments", "binds"):
            _require(type(row[name]) is list)
        row["extra_argv"], row["arguments"] = tuple(row["extra_argv"]), tuple(row["arguments"])
        binds = []
        for b in row["binds"]:
            b = dict(_object(b, DirectoryBind))
            cls = RetainedBind if b["target"] in _RETAINED_PATHS else DirectoryBind
            pin_cls = (
                FilePin
                if b["target"] in {"/private/worker.json", "/private/config.json"}
                else InodePin
            )
            b["pin"] = pin_cls(**_object(b["pin"], pin_cls))
            binds.append(cls(**b))
        row["binds"] = tuple(binds)
        launches.append(LaunchSpec(**row))
    data["launches"] = tuple(launches)
    return AssemblyConfig(**data)


@contextmanager
def _open_chain(
    path: str, *, directory: bool = True, protected: bool = False, mapped: bool = False
) -> Iterator[int]:
    """Component-by-component O_NOFOLLOW; caller holds final descriptor across bind."""
    _path(path)
    fd = os.open("/", os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        parts = Path(path).parts[1:]
        for i, part in enumerate(parts):
            if protected:
                info = os.fstat(fd)
                _require(
                    info.st_uid in ({0, 65534} if mapped else {0, HOST_ID})
                    and not info.st_mode & 0o022
                )
            flags = os.O_CLOEXEC | os.O_NOFOLLOW
            flags |= (
                (os.O_PATH | os.O_DIRECTORY)
                if directory or i < len(parts) - 1
                else (os.O_RDONLY | os.O_NONBLOCK)
            )
            new = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = new
        yield fd
    finally:
        os.close(fd)


def _protected_bytes(path: str, *, mapped: bool = False) -> bytes:
    with _open_chain(path, directory=False, protected=True, mapped=mapped) as fd:
        before = os.fstat(fd)
        _require(stat.S_ISREG(before.st_mode) and before.st_uid == (0 if mapped else HOST_ID))
        _require(stat.S_IMODE(before.st_mode) == 0o600 and before.st_nlink == 1)
        _require(before.st_size <= _MAX_ASSEMBLY)
        raw = os.read(fd, _MAX_ASSEMBLY + 1)
        after = os.fstat(fd)
        attributes = (
            "st_dev",
            "st_ino",
            "st_uid",
            "st_gid",
            "st_mode",
            "st_nlink",
            "st_size",
            "st_mtime_ns",
            "st_ctime_ns",
        )
        _require(all(getattr(before, n) == getattr(after, n) for n in attributes))
        _require(len(raw) == before.st_size)
        return raw


def load_assembly(path: str | Path) -> AssemblyConfig:
    """Read only a host-1000-owned 0600 JSON below protected no-symlink ancestors."""
    return _decode(_protected_bytes(_path(str(path))))


def build_argv(
    assembly_path: str | Path,
    operation: str,
    subject: str | None = None,
    extra_argv: tuple[str, ...] = (),
) -> tuple[str, ...]:
    """Parent API. No shell, no arbitrary suffix; includes -I -B and exact selector."""
    path = _path(str(assembly_path))
    config = load_assembly(path)
    config.select(operation, subject, extra_argv)
    return (
        config.host_python,
        "-I",
        "-B",
        config.host_script,
        "--assembly",
        path,
        operation,
        *((subject,) if subject is not None else ()),
        *extra_argv,
    )


def validate_argv(
    argv: Sequence[str],
    assembly_path: str | Path,
    operation: str,
    subject: str | None = None,
    extra_argv: tuple[str, ...] = (),
) -> bool:
    """Exact tuple equality, raising ValueError on mismatch (not an API-view attestation)."""
    _require(not isinstance(argv, str | bytes))
    _require(tuple(argv) == build_argv(assembly_path, operation, subject, extra_argv))
    return True


def _selector(config: AssemblyConfig, args: Sequence[str]) -> LaunchSpec:
    # No option parser ambiguity: every tail has exactly one pre-registered spelling.
    matches = [
        s
        for s in config.launches
        if tuple(args)
        == (s.operation, *((s.subject,) if s.subject is not None else ()), *s.extra_argv)
    ]
    _require(len(matches) == 1)
    return matches[0]


def _namespace(name: str) -> tuple[int, int]:
    info = os.stat("/proc/self/ns/" + name)
    return info.st_dev, info.st_ino


def parse_id_map(text: str) -> tuple[tuple[int, ...], ...]:
    try:
        result = tuple(tuple(int(n) for n in line.split()) for line in text.splitlines())
    except ValueError:
        raise ValueError(_ERROR) from None
    _require(result == ID_MAP)
    return result


def _check_maps() -> None:
    for name in ("uid_map", "gid_map"):
        parse_id_map(Path("/proc/self", name).read_text(encoding="ascii"))


def _check_network(config: AssemblyConfig) -> None:
    _require(config.trusted_network_no_docker is True)
    _require(_namespace("net") == (config.network_dev, config.network_ino))
    # Read only kernel socket metadata. No socket is opened and no address is contacted.
    for name in ("tcp", "tcp6"):
        for line in Path("/proc/net", name).read_text(encoding="ascii").splitlines()[1:]:
            columns = line.split()
            _require(len(columns) >= 4)
            if columns[3] == "0A":
                _require(int(columns[1].rsplit(":", 1)[1], 16) not in {2375, 2376})


def _check_host_code(path: str) -> None:
    # Host Python may be the standard distro symlink; resolve it before checking.
    path = str(Path(path).resolve(strict=True))
    with _open_chain(path, directory=False, protected=True) as fd:
        info = os.fstat(fd)
        _require(
            stat.S_ISREG(info.st_mode) and info.st_uid in {0, HOST_ID} and not info.st_mode & 0o022
        )


def _close_fds() -> None:
    # Single-threaded launcher/setup/reaper: no concurrent FD creators. Procfs
    # exists both before and after chroot. Enumerate rather than closerange to
    # INT_MAX: some CPython builds loop billions of close syscalls. This also
    # closes inherited FDs ABOVE a subsequently lowered RLIMIT_NOFILE.
    for name in os.listdir("/proc/self/fd"):
        fd = int(name)
        if fd > 2:
            try:
                os.close(fd)
            except OSError as error:
                if error.errno != 9:  # listdir's transient FD is already closed.
                    raise


def _stdio() -> None:
    for fd in (0, 1):
        _require(stat.S_ISFIFO(os.fstat(fd).st_mode) and not os.isatty(fd))
        os.set_inheritable(fd, True)
    null = os.open("/dev/null", os.O_WRONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    try:
        _require(
            stat.S_ISCHR(os.fstat(null).st_mode) and os.fstat(null).st_rdev == os.makedev(1, 3)
        )
        os.dup2(null, 2)
    finally:
        if null != 2:
            os.close(null)


def _unshare_command(
    config: AssemblyConfig,
    path: str,
    digest: str,
    stage: str,
    before_user: tuple[int, int],
    before_mount: tuple[int, int],
    before_pid: tuple[int, int],
    spec: LaunchSpec,
) -> tuple[str, ...]:
    return (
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
        config.host_python,
        "-I",
        "-B",
        config.host_script,
        "--_child",
        path,
        digest,
        stage,
        *(str(n) for n in (*before_user, *before_mount, *before_pid)),
        spec.operation,
        *((spec.subject,) if spec.subject is not None else ()),
        *spec.extra_argv,
    )


def launch(spec: LaunchSpec, *, assembly: AssemblyConfig, assembly_path: str | Path) -> int:
    """Execute one registered spec and wait. No mount/unshare occurs on import/validation.

    API-view equivalence, lifecycle, lane plan, tokens, slot and readiness remain
    the backend's responsibility. Do not invoke from an API process. Call with
    private non-TTY pipes and clean env; do not transcript them or apply a kill
    deadline to possibly admitted recording work.
    """
    _require(type(spec) is LaunchSpec and type(assembly) is AssemblyConfig)
    _require(
        sys.platform == "linux"
        and os.getresuid() == (HOST_ID,) * 3
        and os.getresgid() == (HOST_ID,) * 3
    )
    _require(spec == assembly.select(spec.operation, spec.subject, spec.extra_argv))
    _close_fds()
    _stdio()
    os.umask(0o077)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.environ.clear()
    os.environ.update(_ENV)
    path = _path(str(assembly_path))
    raw = _protected_bytes(path)
    _require(_decode(raw) == assembly)
    _require(str(Path(__file__).absolute()) == assembly.host_script)
    for code in (assembly.host_python, assembly.host_script, "/usr/bin/unshare"):
        _check_host_code(code)
    with _open_chain(assembly.rootfs, protected=True) as fd:
        assembly.rootfs_pin.check(os.fstat(fd))
    _check_network(assembly)
    before_user, before_mount = _namespace("user"), _namespace("mnt")
    before_pid = _namespace("pid")
    # /tmp mountpoint contains no host data. It is removed by parent only after child exit.
    with tempfile.TemporaryDirectory(prefix="ear-mapped-", dir="/tmp") as stage:
        command = _unshare_command(
            assembly,
            path,
            hashlib.sha256(raw).hexdigest(),
            stage,
            before_user,
            before_mount,
            before_pid,
            spec,
        )
        # Install BEFORE spawning. Forwarding a signal cannot prove the worker
        # has not already admitted work; unshare --fork also absorbs TERM/INT.
        with _drain_signals(inherit=True):
            child = subprocess.Popen(command, cwd="/", env=dict(_ENV), close_fds=True)
            code = child.wait()  # No Popen context manager / timeout / exception-time kill.
            return 128 - code if code < 0 else code


@contextmanager
def _drain_signals(*, inherit: bool = False) -> Iterator[None]:
    previous = {}
    try:
        for signum in _DRAIN_SIGNALS:
            # SIG_IGN survives exec into unshare; a Python handler does not.
            # PID 1 installs a real no-op handler (init must catch signals).
            handler = signal.SIG_IGN if inherit else (lambda _signum, _frame: None)
            previous[signum] = signal.signal(signum, handler)
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


class Linux:
    """Small ctypes ABI surface; all failed syscalls are fatal, never a fallback."""

    def __init__(self) -> None:
        self.libc = ctypes.CDLL(None, use_errno=True)
        self.libc.mount.argtypes = [
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_ulong,
            ctypes.c_char_p,
        ]
        self.libc.mount.restype = ctypes.c_int
        self.libc.prctl.argtypes = [
            ctypes.c_int,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_ulong,
            ctypes.c_ulong,
        ]
        self.libc.prctl.restype = ctypes.c_int
        for name in ("setfsuid", "setfsgid"):
            getattr(self.libc, name).argtypes = [ctypes.c_uint]
            getattr(self.libc, name).restype = ctypes.c_int

    def mount(
        self, source: str | None, target: str, kind: str | None, flags: int, data: str | None = None
    ) -> None:
        def encoded(s):
            return None if s is None else os.fsencode(s)

        if (
            self.libc.mount(encoded(source), encoded(target), encoded(kind), flags, encoded(data))
            != 0
        ):
            raise OSError(ctypes.get_errno(), _ERROR)

    def prctl(self, op: int, arg: int = 0, second: int = 0) -> int:
        value = self.libc.prctl(op, arg, second, 0, 0)
        if value < 0:
            raise OSError(ctypes.get_errno(), _ERROR)
        return value

    def fsuid(self, value: int = -1) -> int:
        return self.libc.setfsuid(value)

    def fsgid(self, value: int = -1) -> int:
        return self.libc.setfsgid(value)

    def clear_caps(self) -> None:
        class Header(ctypes.Structure):
            _fields_ = [("version", ctypes.c_uint32), ("pid", ctypes.c_int)]

        class Data(ctypes.Structure):
            _fields_ = [
                ("effective", ctypes.c_uint32),
                ("permitted", ctypes.c_uint32),
                ("inheritable", ctypes.c_uint32),
            ]

        header = Header(0x20080522, 0)
        data = (Data * 2)()
        self.libc.capset.argtypes = [ctypes.POINTER(Header), ctypes.POINTER(Data)]
        self.libc.capset.restype = ctypes.c_int
        if self.libc.capset(ctypes.byref(header), data) != 0:
            raise OSError(ctypes.get_errno(), _ERROR)


@contextmanager
def _mapped_fs(linux: Linux) -> Iterator[None]:
    """Keep euid/cap SYS_ADMIN at ns0; only mapped source resolution/bind uses fsuid."""
    _require(linux.fsuid() == 0 and linux.fsgid() == 0)
    try:
        linux.fsgid(MAPPED_ID)
        linux.fsuid(MAPPED_ID)
        # setfsuid silently fails: always query and compare, including restoration.
        _require(linux.fsuid() == MAPPED_ID and linux.fsgid() == MAPPED_ID)
        yield
    finally:
        linux.fsuid(0)
        linux.fsgid(0)
        _require(linux.fsuid() == 0 and linux.fsgid() == 0)


@contextmanager
def _open_mapped_source(linux: Linux, binding: DirectoryBind | RetainedBind) -> Iterator[int]:
    """Cross host-0700 ancestors as ns0, then walk mapped components as fsuid.

    O_PATH can pin the first mapped-owned directory without reading/searching
    its contents as ns0. All subsequent searches are relative to that FD as
    mapped UID/GID. Ancestors/control dirs are NEVER bind sources. Every open
    is O_NOFOLLOW and every FD (including ancestors) closes before chroot.
    """
    _require(linux.fsuid() == 0 and linux.fsgid() == 0)
    if type(binding) is RetainedBind and binding.pin.uid == HOST_ID:
        with _open_chain(binding.source, protected=True, mapped=True) as fd:
            binding.pin.check(os.fstat(fd), mapped=True)
            _no_nested_mounts(binding.source)
            if binding.recording_socket:
                _check_recording_socket(fd)
            yield fd
        return
    if binding.storage_socket:
        with _open_chain(binding.source, protected=True, mapped=True) as fd:
            binding.pin.check(os.fstat(fd), mapped=True)
            _no_nested_mounts(binding.source)
            yield fd
        return
    if binding.recording_socket:
        # These exact host-owned dirs are NOT mapped roots. Resolve their host
        # 0700 ancestors and bind as ns0; switching fsuid here loses traversal.
        with _open_chain(binding.source, protected=True, mapped=True) as fd:
            binding.pin.check(os.fstat(fd), mapped=True)
            _no_nested_mounts(binding.source)
            _check_recording_socket(fd)
            yield fd
        return
    flags = os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open("/", flags)
    parts = Path(binding.source).parts[1:]
    try:
        for _boundary, part in enumerate(parts):
            new = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = new
            if os.fstat(fd).st_uid == MAPPED_ID:
                break
        else:
            raise ValueError(_ERROR)  # No mapped-owned boundary, never bind host control.
        with _mapped_fs(linux):
            for index, part in enumerate(parts[_boundary + 1 :], start=_boundary + 1):
                leaf_flags = flags
                if type(binding.pin) is FilePin and index == len(parts) - 1:
                    leaf_flags &= ~os.O_DIRECTORY
                new = os.open(part, leaf_flags, dir_fd=fd)
                os.close(fd)
                fd = new
            binding.pin.check(os.fstat(fd), mapped=True)
            if type(binding) is RetainedBind:
                _no_nested_mounts(binding.source)
                if type(binding.pin) is FilePin:
                    _require(os.fstat(fd).st_nlink == 1)
            yield fd
    finally:
        os.close(fd)


def _no_nested_mounts(path: str) -> None:
    # Nonrecursive bind is mandatory but not a substitute for rejecting a
    # socket/file mount hidden underneath a reviewed source directory.
    for line in Path("/proc/self/mountinfo").read_text(encoding="ascii").splitlines():
        left, separator, right = line.partition(" - ")
        columns = left.split()
        _require(bool(separator) and len(columns) >= 6 and len(right.split()) >= 3)
        mountpoint = re.sub(r"\\(040|011|012|134)", lambda match: chr(int(match[1], 8)), columns[4])
        _require(mountpoint.startswith("/"))
        _require(not mountpoint.startswith(path + "/"))


def _check_recording_socket(directory: int) -> os.stat_result:
    info = os.stat("execution.sock", dir_fd=directory, follow_symlinks=False)
    _require(
        (info.st_uid, info.st_gid, info.st_mode, info.st_nlink) == (0, 0, stat.S_IFSOCK | 0o622, 1)
    )
    return info


def _fd_path(fd: int) -> str:
    return "/proc/self/fd/" + str(fd)


def _bind(
    linux: Linux,
    source: str,
    target: str,
    *,
    read_only: bool,
    executable: bool = False,
    device: bool = False,
) -> None:
    # NEVER MS_REC: nested mounts in a source are not copied into this view.
    linux.mount(source, target, None, _MS_BIND)
    linux.mount(None, target, None, _MS_PRIVATE)
    flags = _MS_NOSUID | (0 if device else _MS_NODEV) | (0 if executable else _MS_NOEXEC)
    linux.mount(
        None, target, None, _MS_REMOUNT | _MS_BIND | flags | (_MS_RDONLY if read_only else 0)
    )


def _mkdir(path: Path, mode: int = 0o755) -> None:
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(mode)


def _check_mounted(path: Path, pin: InodePin, *, read_only: bool) -> None:
    pin.check(path.stat(follow_symlinks=False), mapped=True)
    flags = os.statvfs(path).f_flag
    expected = os.ST_NOSUID | os.ST_NODEV | os.ST_NOEXEC
    _require(flags & expected == expected and bool(flags & os.ST_RDONLY) == read_only)


def _assemble(linux: Linux, config: AssemblyConfig, spec: LaunchSpec, stage: str) -> None:
    root = Path(stage)
    # The only recursive mount operation is making the entire NEW namespace private.
    linux.mount(None, "/", None, _MS_REC | _MS_PRIVATE)
    linux.mount("tmpfs", stage, "tmpfs", _SAFE_MOUNT, "mode=0755,size=16m,nr_inodes=4096")
    with _open_chain(config.rootfs, protected=True, mapped=True) as rootfd:
        config.rootfs_pin.check(os.fstat(rootfd), mapped=True)
        for name in _ROOTFS_DIRS:
            target = root / name
            _mkdir(target)
            # Normalized rootfs dirs must be REAL dirs, never a path back to the host.
            fd = os.open(
                name, os.O_PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=rootfd
            )
            try:
                info = os.fstat(fd)
                _require(info.st_uid == 0 and not info.st_mode & 0o022)
                _bind(linux, _fd_path(fd), str(target), read_only=True, executable=name != "etc")
                actual = target.stat()
                _require((actual.st_dev, actual.st_ino) == (info.st_dev, info.st_ino))
            finally:
                os.close(fd)
    for name in ("bin", "sbin", "lib", "lib64"):
        (root / name).symlink_to("usr/" + name)
    _mkdir(root / "ear-c32")
    for b in spec.binds:
        target = root / b.target.lstrip("/")
        if type(b.pin) is FilePin:
            _mkdir(target.parent)
            target.touch(mode=0o600, exist_ok=False)
        else:
            _mkdir(target)
        # Pin the PARENT before changing fsuid (host stage ancestors are 0700).
        # A pre-bind O_PATH on the target itself keeps pointing UNDER the new
        # mount; private/remount via that FD would fail EINVAL or hit the wrong
        # mount. Re-resolve the trusted leaf through its pinned parent instead.
        with _open_chain(str(target.parent)) as parentfd, _open_mapped_source(linux, b) as sourcefd:
            _bind(
                linux,
                _fd_path(sourcefd),
                _fd_path(parentfd) + "/" + target.name,
                read_only=b.read_only,
            )
        _check_mounted(target, b.pin, read_only=b.read_only)
    if spec.operation == "retained_probe" and spec.extra_argv == ("recording",):
        _mkdir(root / "scratch")
        linux.mount(
            "tmpfs",
            str(root / "scratch"),
            "tmpfs",
            _SAFE_MOUNT,
            "mode=0700,uid=10001,gid=10001,size=64m,nr_inodes=8192",
        )
        # Only two source mounts; aliases let the unchanged mapped client work
        # at the original /opt/ear-formal/peer paths without editing config bytes.
        for _, target in _RECORDING_BINDS:
            (root / target.lstrip("/")).symlink_to("/d" if target.endswith("decode") else "/r")
    _mkdir(root / "tmp")
    linux.mount(
        "tmpfs",
        str(root / "tmp"),
        "tmpfs",
        _SAFE_MOUNT,
        "mode=0700,uid=10001,gid=10001,size=64m,nr_inodes=8192",
    )
    _mkdir(root / "dev")
    (root / "dev/null").touch(mode=0o644)
    _bind(linux, "/dev/null", str(root / "dev/null"), read_only=False, device=True)
    _mkdir(root / "proc")
    # Must run in the first child, NOT unshare's outer parent. Mounting inherited
    # /proc with MS_BIND (including /proc/<parent>/fd) would leak the wrong PID view.
    pid_ns = _mount_proc(linux, str(root / "proc"))
    _check_maps()
    _check_network(config)
    os.chroot(stage)
    os.chdir("/")  # No outside cwd; all proc-visible processes now have this root.
    _close_fds()  # Do not rely on CLOEXEC: PID 1 remains alive without exec.
    linux.mount(None, "/", None, _MS_REMOUNT | _SAFE_MOUNT | _MS_RDONLY)
    _check_proc(expected=pid_ns)
    _check_root()


def _mount_proc(linux: Linux, target: str) -> tuple[int, int]:
    _require(os.getpid() == 1 and os.getppid() == 0)
    pid_ns = _namespace("pid")
    _require(pid_ns == _namespace("pid_for_children"))
    linux.mount("proc", target, "proc", _SAFE_MOUNT | _MS_RDONLY, "subset=pid")
    _check_proc(target, expected=pid_ns)
    return pid_ns


def _check_proc(proc: str = "/proc", *, expected: tuple[int, int] | None = None) -> None:
    """Setup/PID-1 proof: fresh procfs resolves THIS PID, in the current PID ns."""
    root = Path(proc)
    _require(os.getpid() == 1 and os.getppid() == 0)
    _require(os.readlink(root / "self") == "1")
    identities = []
    for name in ("pid", "pid_for_children"):
        info = (root / "self/ns" / name).stat()
        identities.append((info.st_dev, info.st_ino))
    _require(identities[0] == identities[1])
    _require(expected is None or identities[0] == expected)
    # Before any worker is forked there must be exactly one visible task. This
    # also rejects an inherited host procfs even if ns/pid points at the child.
    _require(set(os.listdir(root)) == {"1", "self", "thread-self"})
    status = dict(
        line.split(":", 1)
        for line in (root / "self/status").read_text(encoding="ascii").splitlines()
        if ":" in line
    )
    _require(status["Pid"].strip() == "1" and status["NSpid"].split() == ["1"])
    flags = os.statvfs(root).f_flag
    _require(
        flags & (os.ST_RDONLY | os.ST_NOSUID | os.ST_NODEV | os.ST_NOEXEC)
        == os.ST_RDONLY | os.ST_NOSUID | os.ST_NODEV | os.ST_NOEXEC
    )


def _check_root() -> None:
    root = os.stat("/")
    for path in ("/proc/1/root", "/proc/self/root", "/proc/self/cwd"):
        info = os.stat(path)
        _require((info.st_dev, info.st_ino) == (root.st_dev, root.st_ino))
    # listdir's own transient FD is already closed by the time fstat runs.
    for name in os.listdir("/proc/self/fd"):
        fd = int(name)
        try:
            os.fstat(fd)
        except OSError as error:
            if error.errno != 9:  # EBADF, not an excuse to ignore other failures.
                raise
        else:
            _require(fd <= 2)


def _status() -> dict[str, str]:
    return dict(
        line.split(":", 1)
        for line in Path("/proc/self/status").read_text(encoding="ascii").splitlines()
        if ":" in line
    )


def _drop(linux: Linux, last: int) -> None:
    os.setgroups([])  # Fail if newgidmap/setgroups=allow was unavailable; no host group survives.
    # Clear ambient and bounding sets while CAP_SETPCAP is still available.
    linux.prctl(47, 4)  # PR_CAP_AMBIENT, PR_CAP_AMBIENT_CLEAR_ALL.
    _require(type(last) is int and 0 <= last < 64)
    for cap in range(last + 1):
        linux.prctl(24, cap)  # PR_CAPBSET_DROP
    linux.prctl(8, 0)  # PR_SET_KEEPCAPS = 0.
    linux.prctl(38, 1)  # PR_SET_NO_NEW_PRIVS (irreversible).
    os.setresgid(MAPPED_ID, MAPPED_ID, MAPPED_ID)
    os.setresuid(MAPPED_ID, MAPPED_ID, MAPPED_ID)
    linux.clear_caps()
    linux.prctl(4, 0)  # PR_SET_DUMPABLE, after changing UID.


def check_posture(spec: LaunchSpec) -> None:
    """Post-drop PID-1 proof, before any work or native descendant exists."""
    _require(os.getresuid() == (MAPPED_ID,) * 3 and os.getresgid() == (MAPPED_ID,) * 3)
    _require(os.getgroups() == [])
    info = _status()
    _require(info["NoNewPrivs"].strip() == "1")
    _require(all(int(info[n], 16) == 0 for n in ("CapEff", "CapPrm", "CapBnd", "CapAmb", "CapInh")))
    _require(tuple(map(int, info["Uid"].split())) == (MAPPED_ID,) * 4)
    _require(tuple(map(int, info["Gid"].split())) == (MAPPED_ID,) * 4)
    _check_maps()
    for b in spec.binds:
        _check_mounted(Path(b.target), b.pin, read_only=b.read_only)
        if b.recording_socket:
            _no_nested_mounts(b.target)
            with _open_chain(b.target) as fd:
                b.pin.check(os.fstat(fd), mapped=True)
                _check_recording_socket(fd)
    for path in (
        "/home",
        "/root",
        "/run",
        "/var",
        "/sys",
        "/proc/sys",
        "/var/run/docker.sock",
        "/run/user/1000",
    ):
        _require(not os.path.lexists(path))
    if spec.operation == "retained_probe":
        _check_retained_posture(spec)
    _check_proc()
    _check_root()


def _check_retained_posture(spec: LaunchSpec) -> None:
    if spec.extra_argv == ("recording",):
        scratch = Path("/scratch")
        info = scratch.lstat()
        _require((info.st_uid, info.st_gid, info.st_mode) == (10001, 10001, stat.S_IFDIR | 0o700))
        flags = os.statvfs(scratch).f_flag
        _require(
            flags & (os.ST_NOSUID | os.ST_NODEV | os.ST_NOEXEC)
            == os.ST_NOSUID | os.ST_NODEV | os.ST_NOEXEC
        )
        _require(not flags & os.ST_RDONLY)
        mounts = [
            line
            for line in Path("/proc/self/mountinfo").read_text().splitlines()
            if line.split()[4] == "/scratch"
        ]
        _require(len(mounts) == 1 and mounts[0].split(" - ")[1].split()[0] == "tmpfs")
        _require(not list(scratch.iterdir()))
        for _, target in _RECORDING_BINDS:
            _require(os.readlink(target) == ("/d" if target.endswith("decode") else "/r"))
        # Reject a merely registered, absent, stock or substituted wrapper.
        boot = (
            'import runpy,sys; sys.path.insert(0,"/opt/ear-c32"); '
            'runpy.run_module("octopus_mapped_offline",run_name="__main__")'
        )
        for name in ("ffmpeg", "ffprobe", "recognize"):
            path = Path("/opt/ear-formal/peer") / name
            command = ("/usr/bin/python3", "-I", "-B", "-c", boot, name)
            expected = f'#!/bin/sh\nexec {shlex.join(command)} "$@"\n'.encode()
            _require(path.read_bytes() == expected)
            info = path.lstat()
            _require((info.st_uid, info.st_gid, info.st_mode) == (0, 0, stat.S_IFREG | 0o755))
        for path in (
            "/opt/ear-c32/octopus_mapped_offline.py",
            "/opt/ear-c32/ear_recording_offline.py",
        ):
            info = os.lstat(path)
            _require(
                stat.S_ISREG(info.st_mode)
                and info.st_size > 0
                and info.st_uid == 0
                and not info.st_mode & 0o022
            )
        _require(os.access("/usr/bin/python3", os.X_OK) and os.access("/bin/sh", os.X_OK))


def _exec(spec: LaunchSpec, config: AssemblyConfig) -> NoReturn:
    if spec.entrypoint.startswith("@"):
        # Builtins are copied from this already-reviewed host code into a fixed -c
        # string. No config or HTTP input is interpreted as source code.
        if spec.operation == "retained_probe":
            code = _PROBE_CODE.rsplit("print(", 1)[0] + _RETAINED_PROBE_CODE
            proof = {b.target: [b.pin.dev, b.pin.ino, b.read_only] for b in spec.binds}
            args = (spec.extra_argv[0], json.dumps(proof, separators=(",", ":")))
        else:
            code = _PROBE_CODE if spec.entrypoint == "@probe" else _UNCLAIMED_CODE
            args = () if spec.subject is None else (spec.subject,)
        command = (config.runtime_python, "-I", "-B", "-c", code, *args)
    else:
        command = (config.runtime_python, "-I", "-B", "-c", _BOOT, spec.entrypoint, *spec.arguments)
    env = dict(_EXEC_ENV)
    if spec.subject is None and (
        (spec.operation, spec.extra_argv, spec.entrypoint)
        in {
            ("directory", (), "/opt/ear-c32/managed_directory_worker.py"),
            ("service_prepare", (), "/opt/ear-c32/octopus_mapped_worker.py"),
            ("service_verify", (), "/opt/ear-c32/octopus_mapped_worker.py"),
        }
        or (
            spec.operation == "layout"
            and spec.entrypoint == "/opt/ear-c32/mapped_lane_layout.py"
            and spec.extra_argv
            in tuple(
                (op, "/ear-c32/api-config/api.json") for op in ("prepare", "verify", "publish")
            )
        )
    ):
        # Describe the exact protected configuration this launcher actually selected,
        # not an assembly re-read by the host after speculative namespace startup.
        env["EAR_FIXED_HELPER_PROOF"] = hashlib.sha256(repr((config, spec)).encode()).hexdigest()
    os.execve(config.runtime_python, command, env)
    raise AssertionError("exec returned")


_PROBE_CODE = """import json,os
from pathlib import Path
s=dict(x.split(":",1) for x in Path("/proc/self/status").read_text().splitlines() if ":" in x)
assert os.getresuid()==(10001,)*3 and os.getresgid()==(10001,)*3 and not os.getgroups()
assert os.getpid()>1 and os.readlink("/proc/self")==str(os.getpid())
assert s["NSpid"].split()==[str(os.getpid())]
a=os.stat("/proc/self/ns/pid"); b=os.stat("/proc/self/ns/pid_for_children")
assert (a.st_dev,a.st_ino)==(b.st_dev,b.st_ino)
fd=os.open("/tmp",os.O_RDONLY|os.O_DIRECTORY)
try: assert os.stat("/proc/self/fd/"+str(fd)).st_ino==os.fstat(fd).st_ino
finally: os.close(fd)
assert s["NoNewPrivs"].strip()=="1"
assert all(int(s[k],16)==0 for k in ("CapEff","CapPrm","CapBnd","CapAmb","CapInh"))
print('{"status":"verified"}',flush=True)
"""
_RETAINED_PROBE_CODE = """import sys
role=sys.argv[1]; expected=json.loads(sys.argv[2]); paths={}
for path,(dev,ino,ro) in expected.items():
    info=os.stat(path,follow_symlinks=False)
    assert (info.st_dev,info.st_ino)==(dev,ino)
    assert bool(os.statvfs(path).f_flag & os.ST_RDONLY)==ro
    paths[path]={"same_inode":True,"read_only":ro,"uid":info.st_uid,"gid":info.st_gid}
if role=="recording":
    assert not list(Path("/scratch").iterdir())
    paths["/scratch"]={"private_tmpfs":True,"uid":10001,"mode":"0700"}
    for name in ("ffmpeg","ffprobe","recognize"):
        assert os.access("/opt/ear-formal/peer/"+name,os.X_OK)
    for path in ("/d","/r"):
        alias="/ear-c32/offline-"+("decode" if path=="/d" else "recognize")
        assert os.path.samefile(path,alias)
print(json.dumps({"status":"paths_verified","role":role,"paths":paths,
                  "network_verified":False,"peer_verified":False,"execution_enabled":False}),flush=True)
"""

_UNCLAIMED_CODE = """import os,stat,sys
subject=sys.argv[1]
for parent,name in (("/ear-c32/registry",subject+".json"),("/ear-c32/resources",subject)):
    fd=os.open(parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_CLOEXEC)
    try:
        try: os.stat(name,dir_fd=fd,follow_symlinks=False)
        except FileNotFoundError: pass
        else: raise SystemExit(1)
    finally: os.close(fd)
print('{"status":"unclaimed"}',flush=True)
"""


def _run_pid1(spec: LaunchSpec, config: AssemblyConfig) -> int:
    """Unprivileged init: never signal work, never exit while descendants remain.

    Returning merely on the primary child's exit would let the kernel SIGKILL
    its still-running native descendants. Keep the primary exit status but wait
    for ECHILD (including adopted/double-forked children), without a deadline.
    """
    _require(os.getpid() == 1)
    # Inherited SIG_IGN/SA_NOCLDWAIT would discard primary status and break reap.
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    with _drain_signals():
        primary = os.fork()
        if primary == 0:
            try:
                for signum in _DRAIN_SIGNALS:
                    signal.signal(signum, signal.SIG_DFL)
                _close_fds()
                _exec(spec, config)
            except BaseException:
                os._exit(1)  # Never fall into the reaper/main in the forked worker.
        # Only work owns the private pipes. Do not keep stdin/stdout alive in init.
        os.close(0)
        os.close(1)
        code = None
        while True:
            try:
                pid, status = os.waitpid(-1, 0)
            except InterruptedError:
                continue
            except ChildProcessError:
                break
            if pid == primary:
                code = os.waitstatus_to_exitcode(status)
        _require(code is not None)
        assert code is not None
        return 128 - code if code < 0 else code


def _child(args: list[str]) -> int:
    _require(len(args) >= 10)
    path, digest, stage, *tail = args
    _require(bool(re.fullmatch(r"[a-f0-9]{64}", digest)))
    old_user = tuple(map(int, tail[:2]))
    old_mount = tuple(map(int, tail[2:4]))
    old_pid = tuple(map(int, tail[4:6]))
    _require(_namespace("user") != old_user and _namespace("mnt") != old_mount)
    new_pid = _namespace("pid")
    _require(new_pid != old_pid and new_pid == _namespace("pid_for_children"))
    _require(os.getpid() == 1 and os.getppid() == 0)
    _require(os.getresuid() == (0,) * 3 and os.getresgid() == (0,) * 3)
    _check_maps()
    raw = _protected_bytes(path, mapped=True)
    _require(hashlib.sha256(raw).hexdigest() == digest)
    config = _decode(raw)
    spec = _selector(config, tail[6:])
    _require(str(Path(__file__).absolute()) == config.host_script)
    _check_network(config)
    # The parent-created mountpoint must be empty, ns0-owned 0700, below real /tmp.
    _require(str(Path(stage).parent) == "/tmp" and Path(stage).name.startswith("ear-mapped-"))
    with _open_chain(stage) as fd:
        info = os.fstat(fd)
        _require(info.st_uid == 0 and stat.S_IMODE(info.st_mode) == 0o700)
    _require(not os.listdir(stage))
    _close_fds()
    linux = Linux()
    # Read this before chroot; never expose global /proc/sys just for cap_last_cap.
    last = int(Path("/proc/sys/kernel/cap_last_cap").read_text(encoding="ascii"))
    _require(0 <= last < 64)
    _assemble(linux, config, spec, stage)
    _require(_namespace("pid") == new_pid)
    _drop(linux, last)
    check_posture(spec)
    _close_fds()
    os.umask(0o077)
    return _run_pid1(spec, config)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        if args[:1] == ["--_child"]:
            return _child(args[1:])
        _require(len(args) >= 3 and args[0] == "--assembly")
        path = _path(args[1])
        config = load_assembly(path)
        return launch(_selector(config, args[2:]), assembly=config, assembly_path=path)
    except Exception:
        # Never echo argv, configuration, mounts, request frames or child output.
        os.write(2, b"mapped launcher unavailable\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

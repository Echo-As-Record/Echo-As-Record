#!/usr/bin/env python3
"""Fixed C32 client adapter; no server, model, path or UID selection at runtime.

Build only: python THIS_FILE install-shims STAGING_OFFLINE_DIRECTORY.
Install this file and the unchanged tools/ear_recording_offline.py side by side
in /opt/ear-c32; generated shims use /usr/bin/python3, not the build interpreter.
The trusted immutable rootfs and fresh subset=pid procfs belong to the launcher.

A real procfs root belongs to initial-namespace UID/GID 0. Neither host ID 0
is mapped by ID_MAP, so its stat ownership exposes the current overflow UID/GID
without /proc/sys. Reject either sentinel == expected server ID 0. Do NOT assume
65534, or infer non-sentinel identity merely from the existence of a mapping.
The host must keep mapping/overflow policy stable for the run (as with stock).
"""

from __future__ import annotations

import os
import shlex
import socket
import stat
import struct
import sys
from pathlib import Path

ID_MAP = ((0, 1000, 1), (1, 100000, 65536))
_SOCKETS = {
    "ffmpeg": "/ear-c32/offline-decode/execution.sock",
    "ffprobe": "/ear-c32/offline-decode/execution.sock",
    "recognize": "/ear-c32/offline-recognize/execution.sock",
}
_BOOT = (
    'import runpy,sys; sys.path.insert(0,"/opt/ear-c32"); '
    'runpy.run_module("octopus_mapped_offline",run_name="__main__")'
)
_UCRED = struct.Struct("=iII")
_ERROR = "mapped offline unavailable"


def _require(condition: bool) -> None:
    if not condition:
        raise ValueError(_ERROR)


def _check_explicit_uid(expected_uid: int) -> None:
    _require(type(expected_uid) is int and expected_uid == 0 and sys.platform == "linux")
    _require(os.getresuid() == (10001,) * 3 and os.getresgid() == (10001,) * 3)
    _require(os.getgroups() == [])
    for name in ("uid_map", "gid_map"):
        rows = Path("/proc/self", name).read_text(encoding="ascii").splitlines()
        _require(tuple(tuple(map(int, row.split())) for row in rows) == ID_MAP)
    # Prove this is the whole, unshadowed procfs root, not a substituted inode.
    roots = []
    for line in Path("/proc/self/mountinfo").read_text(encoding="ascii").splitlines():
        left, sep, right = line.partition(" - ")
        fields, fs = left.split(), right.split()
        _require(bool(sep) and len(fields) >= 6 and len(fs) >= 3)
        _require(not fields[4].startswith("/proc/"))
        if fields[4] == "/proc":
            _require(fields[3] == "/" and fs[0] == "proc")
            _require("subset=pid" in fs[2].split(","))
            roots.append(fields)
    _require(len(roots) == 1)
    info = Path("/proc").lstat()
    _require(stat.S_ISDIR(info.st_mode) and info.st_ino == 1)
    _require(roots[0][2] == f"{os.major(info.st_dev)}:{os.minor(info.st_dev)}")
    flags = os.statvfs("/proc").f_flag
    required = os.ST_RDONLY | os.ST_NOSUID | os.ST_NODEV | os.ST_NOEXEC
    _require(flags & required == required)
    _require(info.st_uid != expected_uid and info.st_gid != 0)


def _peer(sock: socket.socket, expected_uid: int | None) -> None:
    _require(expected_uid == 0)
    _check_explicit_uid(0)
    # This is the actual request socket, checked BEFORE stock sends any bytes.
    # PID 0 is valid for a host listener outside our private PID namespace.
    _, uid, gid = _UCRED.unpack(sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _UCRED.size))
    _require((uid, gid) == (0, 0))


def _client(name: str, args: tuple[str, ...]) -> int:
    import ear_recording_offline as stock

    # Dedicated, single-threaded shim process. Adapt ONLY the two identity hooks;
    # retain stock argument whitelist, framing, caps, deadlines and exit codes.
    # Restore even on rejection, so importing/testing this adapter has no effect
    # on another caller of the stock module. Never expose its general CLI here.
    original = stock._check_explicit_uid, stock._peer
    try:
        stock._check_explicit_uid, stock._peer = _check_explicit_uid, _peer
        return stock._client_call(_SOCKETS[name], name, args, server_uid=0)
    finally:
        stock._check_explicit_uid, stock._peer = original


def install_shims(directory: Path) -> None:
    """Generate three fixed wrappers into an existing, trusted release staging dir."""
    _require(directory.is_absolute() and ".." not in directory.parts)
    info = directory.lstat()
    _require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() == 1000)
    _require(stat.S_IMODE(info.st_mode) == 0o755)
    _require(not any(os.path.lexists(directory / name) for name in _SOCKETS))
    created = []
    try:
        for name in _SOCKETS:
            target = directory / name
            command = ("/usr/bin/python3", "-I", "-B", "-c", _BOOT, name)
            with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o755), "w") as f:
                created.append(target)
                f.write(f'#!/bin/sh\nexec {shlex.join(command)} "$@"\n')
                os.fchmod(f.fileno(), 0o755)  # Build umask must not block mapped 10001.
    except BaseException:
        for target in created:
            target.unlink()
        raise


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        if len(args) == 2 and args[0] == "install-shims":
            install_shims(Path(args[1]))
            return 0
        _require(bool(args) and args[0] in _SOCKETS)
        return _client(args[0], tuple(args[1:]))
    except Exception:
        os.write(2, b"mapped offline unavailable\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

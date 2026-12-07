"""Confined Linux host-control tree erasure. Never follow links or cross mounts.

The initial guard proves this specific lane's plan and static directory ownership.
Re-scan after broker/service shutdown (JetStream legitimately changes while live),
then erase ONLY members of the frozen identity manifest. Only one trusted C32
owner may mutate the tree; other users cannot traverse its private parent.
"""

from __future__ import annotations

import ctypes
import hashlib
import os
import stat
import struct
from contextlib import contextmanager
from pathlib import Path

from ear_api.interaction_paths import (
    _coordinates,
    _directory,
    _mount_id,
    _mounts,
    require_private_settings_root,
)
from provision_accounts import UnknownOutcome

_FLAGS = os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK
_FILES = frozenset(
    [
        "plan.json",
        "standby-db.json",
        "layout-attempt.json",
        "publication-attempt.json",
        "database.json",
        "postgres-cluster.json",
        "broker.json",
        "gateway-intent.json",
        "gateway-ready.json",
        "gateway-start.intent.json",
        "gateway-live.json",
        "gateway-wrapper.lock",
        "lane-launch.json",
        "managed-notes-rule.json",
        "services.json",
        "storage-socket.json",
        "cleanup-gateway-drained.json",
        "cleanup-storage-drained.json",
        "cleanup-gateway-stop.json",
        "cleanup-storage-stop.json",
    ]
)
_DIRS = {"nats", "identities", "extraction-state"}


def _require(ok):
    if not ok:
        raise UnknownOutcome("control tree identity or membership changed")


def _birth(fd):
    # Linux statx ABI (offsets from struct statx in linux/stat.h). Holding the
    # inode fd prevents a lookup race. Birth time, unlike directory ctime,
    # survives deleting children and distinguishes reuse of a freed inode number.
    # If the mounted filesystem/kernel does not supply it we cannot resume
    # a destructive manifest on inode numbers alone.
    buf = ctypes.create_string_buffer(256)
    code = ctypes.CDLL(None).statx(fd, b"", 0x1000, 0x800, ctypes.byref(buf))
    _require(code == 0 and struct.unpack_from("=I", buf.raw, 0)[0] & 0x800)
    sec, nsec = struct.unpack_from("=qI", buf.raw, 80)
    _require(sec > 0 and nsec < 1_000_000_000)
    return sec * 1_000_000_000 + nsec


def _pin(info):
    return [info.st_dev, info.st_ino, info.st_uid, info.st_gid, info.st_mode]


@contextmanager
def _open(parent, name, *, folder):
    fd = os.open(name, _FLAGS | (os.O_DIRECTORY if folder else os.O_PATH), dir_fd=parent)
    try:
        info = os.fstat(fd)
        _require((stat.S_ISDIR if folder else stat.S_ISREG)(info.st_mode))
        _require(
            (info.st_uid, info.st_gid) == (os.geteuid(), os.getegid()) and not info.st_mode & 0o7022
        )
        _require(folder or info.st_nlink == 1)
        _require(_mount_id(fd) == _mount_id(parent))
        stamp = [_birth(fd)] if folder else [_birth(fd), info.st_size, info.st_ctime_ns]
        yield fd, [*_pin(info), *stamp]
    finally:
        os.close(fd)


def _key(parts, pin):
    return hashlib.sha256(
        b"\0".join([*(os.fsencode(p) for p in parts), str(pin).encode()])
    ).hexdigest()


def _allowed(parts, *, folder, owners):
    if len(parts) == 1:
        if parts[0] in (_DIRS if folder else _FILES):
            return True
        return parts[0] in {o + ("-state" if folder else "-state.json") for o in owners}
    base = parts[0]
    if base == "nats":
        if parts[1] == "data":
            return len(parts) > 2 or folder
        return (
            len(parts) == 2
            and not folder
            and parts[1] in {"network.json", "container.json", "server.conf"}
        )
    if base == "identities":
        return (
            len(parts) == 2
            and not folder
            and parts[1]
            in {
                f"{role}{ext}"
                for role in ("api_user", "recording", "extraction", "llm_gateway", *owners)
                for ext in (".json", ".intent.json")
            }
        )
    if base in {o + "-state" for o in owners}:
        tail = parts[1:]
        if folder:
            return tail == ("journal",)
        return tail in {
            ("identity.json",),
            ("runtime.lock",),
            ("health.json",),
            ("journal", "worker.lock"),
            ("journal", "commits.sqlite3"),
        }
    return False


def _no_external_alias(path):
    # Do not wipe through one path while another visible host bind still owns
    # the same tree or a descendant/ancestor. Docker namespace binds are checked
    # independently against live and stopped containers by FreshBroker.
    mounts = _mounts()
    info, (dev, physical) = _coordinates(path, mounts, private=True)
    for mount_id, m in mounts.items():
        if mount_id != info.identity[2] and m.device == dev:
            _require(not (physical.is_relative_to(m.root) or m.root.is_relative_to(physical)))


def root_pin(path: Path):
    require_private_settings_root(path.parent)
    _no_external_alias(path)
    with (
        _directory(path.parent, trusted_parents=True) as parent,
        _open(parent, path.name, folder=True) as (_, pin),
    ):
        _require(stat.S_IMODE(pin[4]) == 0o700)
        return pin


def scan(path: Path, pin, *, stable=False, sealed=None, erase=False, owners=()):
    """Seal arbitrary filenames only under proven dedicated service data roots.

    Paths are never saved: the journal contains hashed path+inode identities.
    Missing sealed members are allowed only after an explicit durable erase intent.
    """
    _no_external_alias(path)
    seen = set()

    def walk(parent, prefix):
        for name in sorted(os.listdir(parent)):
            parts = (*prefix, name)
            _require(len(parts) <= 64 and len(seen) < 32768)
            if stable and parts[0] in {
                "gateway-live.json",
                "cleanup-gateway-drained.json",
                "cleanup-storage-drained.json",
                "cleanup-gateway-stop.json",
                "cleanup-storage-stop.json",
            }:
                continue
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            folder = stat.S_ISDIR(info.st_mode)
            _require(_allowed(parts, folder=folder, owners=owners))
            with _open(parent, name, folder=folder) as (fd, identity):
                _require(identity[:5] == _pin(info))
                key = _key(parts, identity)
                if sealed is not None:
                    _require(key in sealed)
                seen.add(key)
                if folder and not (
                    stable
                    and (parts == ("nats", "data") or parts[0] in {o + "-state" for o in owners})
                ):
                    walk(fd, parts)
                if erase:
                    _require(
                        sealed is not None
                        and _pin(os.stat(name, dir_fd=parent, follow_symlinks=False))
                        == identity[:5]
                    )
                    (os.rmdir if folder else os.unlink)(name, dir_fd=parent)
        if erase:
            os.fsync(parent)

    with _directory(path.parent, trusted_parents=True) as parent:
        with _open(parent, path.name, folder=True) as (fd, identity):
            _require(identity == pin)
            walk(fd, ())
        if erase:
            _require(_pin(os.stat(path.name, dir_fd=parent, follow_symlinks=False)) == pin[:5])
            os.rmdir(path.name, dir_fd=parent)
            os.fsync(parent)
    return sorted(seen)

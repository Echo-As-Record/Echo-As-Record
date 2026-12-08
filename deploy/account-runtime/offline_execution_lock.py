"""Host-side fresh *cooperating* offline lock; never a GPU or process fence.

Initialize only while exclusively creating a new generation, in its empty private
host directory. Consumers/resume must use an independently stored protected pin;
never initialize, discover a replacement, truncate, unlink or repair on failure.
The random file ID rejects accidental inode-number reuse. Host UID 1000 and the
administrator are trusted; they must not replace the generation during operation.
"""

from __future__ import annotations

import fcntl
import os
import re
import secrets
import stat
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

_HOST = 1000
_DIRECTORY = "offline-execution"
_FILE = "lock"
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError("fresh offline execution lock unavailable")


def fresh_lock_path(host_dir: Path) -> Path:
    _require(host_dir.anchor == "/" and host_dir != Path("/") and ".." not in host_dir.parts)
    return host_dir / _DIRECTORY / _FILE


def _private_dir(fd: int) -> None:
    i = os.fstat(fd)
    _require((i.st_uid, i.st_gid, stat.S_IMODE(i.st_mode)) == (_HOST, _HOST, 0o700))


@contextmanager
def _host_directory(path: Path) -> Iterator[int]:
    fresh_lock_path(path)
    _require(os.geteuid() == os.getegid() == _HOST)
    fd = os.open("/", _DIR_FLAGS)
    try:
        for part in path.parts[1:]:
            i = os.fstat(fd)
            _require(i.st_uid in (0, _HOST))
            _require(not i.st_mode & 0o022 or (i.st_uid == 0 and bool(i.st_mode & stat.S_ISVTX)))
            child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        _private_dir(fd)
        yield fd
    finally:
        os.close(fd)


def _fields(path: Path, info: os.stat_result, identity: str) -> dict:
    _require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    _require((info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (_HOST, _HOST, 0o600))
    return dict(
        smoke_path=str(path),
        smoke_device=info.st_dev,
        smoke_inode=info.st_ino,
        smoke_lock_id=identity,
    )


def _named(fd: int, parent: int, name: str) -> None:
    _require(os.path.samestat(os.fstat(fd), os.stat(name, dir_fd=parent, follow_symlinks=False)))


def initialize_fresh_lock(host_dir: Path) -> dict:
    """One-shot for the generation creator, not an idempotent verify-or-create."""
    path = fresh_lock_path(host_dir)
    with _host_directory(host_dir) as host:
        _require(not os.listdir(host))
        os.mkdir(_DIRECTORY, 0o700, dir_fd=host)  # Exclusive even for concurrent creators.
        parent = os.open(_DIRECTORY, _DIR_FLAGS, dir_fd=host)
        try:
            _private_dir(parent)
            fd = os.open(_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _FLAGS, 0o600, dir_fd=parent)
            try:
                identity = secrets.token_hex(32)
                fields = _fields(path, os.fstat(fd), identity)
                _require(os.write(fd, identity.encode("ascii")) == 64)
                os.fsync(fd)
                _named(fd, parent, _FILE)
            finally:
                os.close(fd)
            _named(parent, host, _DIRECTORY)
            os.fsync(parent)
            os.fsync(host)
            return fields
        finally:
            os.close(parent)


def _open_bound(host_dir: Path, binding: Mapping, *, acquire: bool) -> tuple[int | None, dict]:
    path = fresh_lock_path(host_dir)
    _require(binding.get("smoke_path") == str(path))
    identity = binding.get("smoke_lock_id")
    if not isinstance(identity, str) or not re.fullmatch("[0-9a-f]{64}", identity):
        raise ValueError("fresh offline execution lock unavailable")
    _require(type(binding.get("smoke_device")) is int and type(binding.get("smoke_inode")) is int)
    with _host_directory(host_dir) as host:
        parent = os.open(_DIRECTORY, _DIR_FLAGS, dir_fd=host)
        try:
            _private_dir(parent)
            fd = os.open(_FILE, _FLAGS, dir_fd=parent)  # Never create on a consumer path.
            try:
                info = os.fstat(fd)
                fields = _fields(path, info, identity)
                _require(all(binding.get(k) == v for k, v in fields.items()))
                _require(info.st_size == 64 and os.pread(fd, 65, 0) == identity.encode("ascii"))
                if acquire:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        return None, fields
                _named(fd, parent, _FILE)
                _named(parent, host, _DIRECTORY)
                if acquire:
                    held, fd = fd, -1
                    return held, fields
                return None, fields
            finally:
                if fd >= 0:
                    os.close(fd)
        finally:
            os.close(parent)


def fresh_lock_fields(host_dir: Path, binding: Mapping) -> dict:
    """Verify an existing durable pin without acquiring it or deriving a new pin."""
    return _open_bound(host_dir, binding, acquire=False)[1]


def acquire_fresh_lock(host_dir: Path, binding: Mapping) -> int | None:
    """Return owned CLOEXEC descriptor or None on contention. Close to release."""
    return _open_bound(host_dir, binding, acquire=True)[0]

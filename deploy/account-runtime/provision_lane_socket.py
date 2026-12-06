"""Linux Storage-owned HTTP sockets. Only protected host configuration enables them.

The provisioner derives storage-socket.json (0600) under each private lane root
from the trusted storage_socket_root + api_host_uid host inventory. The backend
keeps loopback for host workers. Pre-create the dedicated directory as the
Storage process owner, with no default ACL and exactly a traverse-only ACL for
the API host UID. Keep it host-writable and mount it read-only into the API.
The Storage owner must map to UID 0 on the API side; the API itself runs as
the mapped non-root peer.
"""

from __future__ import annotations

import asyncio
import errno
import os
import re
import socket
import stat
import struct
from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

import uvicorn
from ear_api.interaction_paths import (
    _directory,
    _mount_id,
    _mounts,
    _require_no_nested_mounts,
    require_disjoint_settings,
)
from uvicorn.protocols.http.h11_impl import H11Protocol

_ACL_ACCESS = "system.posix_acl_access"
_ACL_DEFAULT = "system.posix_acl_default"
# Linux UAPI: little-endian version 2, then (tag, permissions, uid/gid) entries.
_ACL_HEADER = struct.pack("<I", 2)
_ACL_ENTRY = struct.Struct("<HHI")
_ACL_UNDEFINED_ID = 0xFFFFFFFF
_PEER = struct.Struct("iII")  # Linux struct ucred: pid, uid, gid
_CONNECTION_SECONDS = 75
_MAX_SOCKET_CONNECTIONS = 32


class _Server(uvicorn.Server):
    @contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield  # The owner drives shutdown of both listeners and relay, together.


@dataclass(frozen=True)
class SocketSpec:
    """A protected, pre-existing per-lane spec, not part of the public runtime DTO."""

    directory: Path
    peer_uid: int
    storage_loopback: bool

    @classmethod
    def from_document(cls, doc: dict, lane_root: Path) -> SocketSpec:
        if (
            set(doc) != {"version", "directory", "peer_uid", "storage_loopback"}
            or type(doc["version"]) is not int
            or doc["version"] != 1
            or not isinstance(doc["directory"], str)
            or type(doc["peer_uid"]) is not int
            or not 0 < doc["peer_uid"] < 2**32 - 1
            or doc["peer_uid"] == os.geteuid()
            or type(doc["storage_loopback"]) is not bool
        ):
            raise ValueError("invalid Storage socket spec")
        directory = Path(doc["directory"])
        if not directory.name or str(directory) != doc["directory"]:
            raise ValueError("canonical Storage socket directory required")
        require_disjoint_settings((), None, (lane_root, directory), ())
        return cls(directory, doc["peer_uid"], doc["storage_loopback"])

    def document(self) -> dict:
        return {
            "version": 1,
            "directory": str(self.directory),
            "peer_uid": self.peer_uid,
            "storage_loopback": self.storage_loopback,
        }

    def listen(self, subject: str) -> AbstractContextManager[UnixListener]:
        return _listener(self.directory, _lane_name(subject), self.peer_uid, shared=True)

    def require_unbound(self, subject: str) -> None:
        name = _lane_name(subject)
        with _checked_directory(self.directory, self.peer_uid, shared=True) as directory:
            try:
                os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                return
        raise ValueError("Storage socket name already exists")

    def listener_pid(self, subject: str) -> int:
        """Check the exact socket and obtain its server PID, without sending HTTP as the owner."""
        name = _lane_name(subject)
        with _checked_directory(self.directory, self.peer_uid, shared=True) as directory:
            fd = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
            try:
                address = f"/proc/self/fd/{fd}"
                inode = _socket_inode(fd, directory)
                _require_socket_acl(fd, _peer_acl(0o6, self.peer_uid, 0o2))
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
                    client.settimeout(1)
                    client.connect(address)
                    pid, uid, _ = _PEER.unpack(
                        client.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _PEER.size)
                    )
                # A rename/replacement between opening the inode and connecting
                # must not let us approve a different name than the API will use.
                with _checked_directory(self.directory, self.peer_uid, shared=True) as current:
                    if (
                        pid <= 0
                        or uid != os.geteuid()
                        or _mount_id(current) != _mount_id(directory)
                        or _identity(os.fstat(current)) != _identity(os.fstat(directory))
                        or _identity(os.stat(name, dir_fd=current, follow_symlinks=False))
                        != _identity(inode)
                    ):
                        raise ValueError("Storage socket binding changed")
                    _socket_inode(fd, current)
                    _require_socket_acl(fd, _peer_acl(0o6, self.peer_uid, 0o2))
                return pid
            finally:
                os.close(fd)


def _lane_name(subject: str) -> str:
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", subject):
        raise ValueError("invalid Storage socket subject")
    return f"{subject}.sock"


def gateway_listener(root: Path) -> AbstractContextManager[UnixListener]:
    """Socket-only mode keeps the stock Gateway's authenticated HTTP client local."""
    return _listener(root, "storage-gateway.sock", os.geteuid(), shared=False)


@dataclass(frozen=True)
class UnixListener:
    sock: socket.socket
    address: str
    inode_address: str
    peer_uid: int


def _read_acl(pinned: str, name: str) -> bytes | None:
    # Follow the procfs magic link to the pinned inode, not its original name.
    # fgetxattr cannot use an O_PATH descriptor directly.
    try:
        return os.getxattr(pinned, name)
    except OSError as exc:
        if exc.errno != errno.ENODATA:
            raise
        return None


def _peer_acl(owner: int, uid: int, permission: int) -> bytes:
    entry = _ACL_ENTRY.pack
    none = _ACL_UNDEFINED_ID
    return b"".join(
        (
            _ACL_HEADER,
            entry(0x01, owner, none),  # ACL_USER_OBJ
            entry(0x02, permission, uid),  # ACL_USER
            entry(0x04, 0, none),  # ACL_GROUP_OBJ
            entry(0x10, permission, none),  # ACL_MASK
            entry(0x20, 0, none),  # ACL_OTHER
        )
    )


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


def _socket_inode(fd: int, directory: int) -> os.stat_result:
    info = os.fstat(fd)
    if (
        not stat.S_ISSOCK(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_nlink != 1
        or _mount_id(fd) != _mount_id(directory)
    ):
        raise ValueError("unsafe Storage socket inode")
    return info


def _require_socket_acl(fd: int, acl: bytes | None) -> None:
    if (
        stat.S_IMODE(os.fstat(fd).st_mode) != (0o620 if acl is not None else 0o600)
        or _read_acl(f"/proc/self/fd/{fd}", _ACL_ACCESS) != acl
    ):
        raise ValueError("unsafe Storage socket ACL")


@contextmanager
def _checked_directory(root: Path, uid: int, *, shared: bool) -> Iterator[int]:
    owner = os.geteuid()
    if shared and (type(uid) is not int or owner == uid or not 0 < uid < 2**32 - 1):
        raise ValueError("a distinct host-visible API UID is required")
    _require_no_nested_mounts(root, _mounts())
    with _directory(root, trusted_parents=True, metadata_only=True) as directory:
        parent = os.fstat(directory)
        directory_path = f"/proc/self/fd/{directory}"
        directory_acl = _peer_acl(0o7, uid, 0o1) if shared else None
        if (
            parent.st_uid != owner
            or stat.S_IMODE(parent.st_mode) != (0o710 if shared else 0o700)
            or os.fstatvfs(directory).f_flag & os.ST_RDONLY
            or _read_acl(directory_path, _ACL_DEFAULT) is not None
            or _read_acl(directory_path, _ACL_ACCESS) != directory_acl
        ):
            raise ValueError("unsafe Storage socket directory")
        yield directory


def require_socket_root(root: Path, uid: int) -> None:
    """The trusted host pre-creates a dedicated, owner-writable shared root."""
    with _checked_directory(root, uid, shared=True):
        pass


@contextmanager
def _listener(root: Path, name: str, uid: int, *, shared: bool) -> Iterator[UnixListener]:
    """Bind once in a trusted directory. A crash leaves a name we will not take over."""
    with (
        _checked_directory(root, uid, shared=shared) as directory,
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock,
    ):
        address = f"/proc/self/fd/{directory}/{name}"
        sock.bind(address)  # Never unlink a pre-existing name, even if no process is listening.
        # Pin the filesystem inode (not sock.fileno(), which identifies a sockfs inode).
        # If it cannot be opened, leave the name alone rather than guessing ownership.
        fd = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
        try:
            inode = _socket_inode(fd, directory)
            try:
                pinned = f"/proc/self/fd/{fd}"
                os.chmod(pinned, 0o600)
                acl = _peer_acl(0o6, uid, 0o2) if shared else None
                if acl is not None:
                    os.setxattr(pinned, _ACL_ACCESS, acl)
                _require_socket_acl(fd, acl)
                yield UnixListener(sock, address, pinned, uid)
            finally:
                # The directory is writable only by the trusted service owner. Even
                # another owner process's replacement observed here is left alone.
                sock.close()
                with suppress(FileNotFoundError):
                    current = os.stat(name, dir_fd=directory, follow_symlinks=False)
                    if _identity(current) == _identity(inode):
                        os.unlink(name, dir_fd=directory)
        finally:
            os.close(fd)


def socket_http_protocol(peers: Mapping[str, int]) -> type[H11Protocol]:
    """Reject wrong UNIX peers before parsing HTTP; retain stock H11 for loopback."""
    peers = dict(peers)

    class SocketHTTP(H11Protocol):
        _admitted = False
        _deadline: asyncio.TimerHandle | None = None

        def connection_made(self, transport: asyncio.Transport) -> None:
            sock = transport.get_extra_info("socket")
            if sock is None:
                transport.abort()
                return
            if sock.family == socket.AF_UNIX:
                try:
                    _, uid, _ = _PEER.unpack(
                        sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _PEER.size)
                    )
                    admitted = (
                        peers.get(sock.getsockname()) == uid
                        and len(self.connections) < _MAX_SOCKET_CONNECTIONS
                    )
                except (OSError, struct.error):
                    admitted = False
                if not admitted:
                    transport.abort()
                    return
                # A total connection deadline, including idle/partial HTTP headers
                # before ASGI starts; Storage itself bounds request-body read time.
                self._deadline = self.loop.call_later(_CONNECTION_SECONDS, transport.abort)
            self._admitted = True
            super().connection_made(transport)

        def data_received(self, data: bytes) -> None:
            if self._admitted:
                super().data_received(data)

        def connection_lost(self, exc: Exception | None) -> None:
            if self._deadline is not None:
                self._deadline.cancel()
            if self._admitted:
                super().connection_lost(exc)

    return SocketHTTP

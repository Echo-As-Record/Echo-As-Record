"""Linux-only HTTP transport over a protected managed-lane Storage socket."""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Callable
from pathlib import Path

import httpx

from ear_api.interaction_paths import (
    _directory,
    _mount_for,
    _mount_id,
    _mounts,
    _require_no_nested_mounts,
)


class StorageSocketRoot:
    """Pin a separate read-only mount; only the trusted host owner publishes sockets."""

    def __init__(self, path: Path) -> None:
        if not path.name:
            raise ValueError("dedicated Storage socket mount required")
        self._path = path
        mounts = _mounts()
        _require_no_nested_mounts(path, mounts)
        with _directory(path, trusted_parents=True, metadata_only=True) as fd:
            self._identity = self._root_identity(fd)
            if _mount_for(mounts, self._identity[2]).point != path:
                raise ValueError("dedicated Storage socket mount required")

    @staticmethod
    def _root_identity(fd: int) -> tuple[int, int, int]:
        info = os.fstat(fd)
        # The host relay owner maps to root inside the API container. A named
        # traverse-only ACL appears as group execute; never grant API write here.
        if (
            os.geteuid() == 0
            or info.st_uid != 0
            or info.st_mode & 0o067
            or not os.fstatvfs(fd).f_flag & os.ST_RDONLY
        ):
            raise ValueError("unsafe Storage socket mount")
        return (info.st_dev, info.st_ino, _mount_id(fd))

    def lane(self, subject: str, origin: str) -> Callable[[], httpx.BaseTransport]:
        address = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{3,4})", origin)
        if (
            not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,31}", subject)
            or address is None
            or not 1024 <= int(address[1]) <= 65535
        ):
            raise ValueError("invalid managed Storage lane")
        name = f"{subject}.sock"
        url = httpx.URL(origin)
        return lambda: _SocketTransport(lambda: self._open(name), url)

    def _open(self, name: str) -> int:
        with _directory(self._path, trusted_parents=True, metadata_only=True) as directory:
            if self._root_identity(directory) != self._identity:
                raise ValueError("Storage socket mount changed")
            fd = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
            try:
                info = os.fstat(fd)
                if (
                    not stat.S_ISSOCK(info.st_mode)
                    or info.st_uid != 0
                    or info.st_nlink != 1
                    or info.st_mode & 0o057
                    or _mount_id(fd) != self._identity[2]
                ):
                    raise ValueError("unsafe Storage socket")
            except BaseException:
                os.close(fd)
                raise
            return fd


class PrivateStorageRoot(StorageSocketRoot):
    """Only for the co-owned portable API and supervisor, never mapped host mode."""

    def __init__(self, path: Path) -> None:
        if not path.name:
            raise ValueError("dedicated private socket directory required")
        self._path = path
        _require_no_nested_mounts(path, _mounts())
        with _directory(path, trusted_parents=True, metadata_only=True) as fd:
            self._identity = self._root_identity(fd)

    @staticmethod
    def _root_identity(fd: int) -> tuple[int, int, int]:
        info = os.fstat(fd)
        if os.geteuid() == 0 or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("unsafe private socket root")
        return (info.st_dev, info.st_ino, _mount_id(fd))

    def _open(self, name: str) -> int:
        with _directory(self._path, trusted_parents=True, metadata_only=True) as directory:
            if self._root_identity(directory) != self._identity:
                raise ValueError("private socket root changed")
            fd = os.open(name, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory)
            try:
                info = os.fstat(fd)
                if (
                    not stat.S_ISSOCK(info.st_mode)
                    or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) != 0o600
                    or info.st_nlink != 1
                    or _mount_id(fd) != self._identity[2]
                ):
                    raise ValueError("unsafe private Storage socket")
            except BaseException:
                os.close(fd)
                raise
            return fd


class _SocketTransport(httpx.BaseTransport):
    def __init__(self, open_socket: Callable[[], int], origin: httpx.URL) -> None:
        self._open_socket = open_socket
        self._origin = (origin.scheme, origin.host, origin.port)
        self._fd: int | None = None
        self._http: httpx.HTTPTransport | None = None

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if (url.scheme, url.host, url.port) != self._origin or url.userinfo:
            raise httpx.ConnectError("unconfigured Storage origin", request=request)
        if self._http is None:
            try:
                self._fd = self._open_socket()
            except (OSError, ValueError):
                raise httpx.ConnectError(
                    "managed Storage socket unavailable", request=request
                ) from None
            # Connect to the checked inode, not a second pathname lookup. A new
            # client may pick up a trusted replacement after a relay restart.
            self._http = httpx.HTTPTransport(
                uds=f"/proc/self/fd/{self._fd}", retries=0, trust_env=False
            )
        return self._http.handle_request(request)

    def close(self) -> None:
        try:
            if self._http is not None:
                self._http.close()
        finally:
            if self._fd is not None:
                os.close(self._fd)
                self._fd = None
            self._http = None

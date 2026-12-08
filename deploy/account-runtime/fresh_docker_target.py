"""Fresh host Docker selectors, captured once by the trusted generation creator.

Only local canonical paths. No Docker invocation, environment resolution, socket
creation, or discovery. Runtime compares the resulting pins before/after use;
an upgrade or daemon restart changing either pin requires deliberate reattestation.
"""

from __future__ import annotations

import os
import re
import stat
from pathlib import Path
from socket import gethostname

_HOST = 1000
_FLAGS = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC | getattr(os, "O_PATH", os.O_RDONLY)


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError("untrusted fresh Docker target")


def canonical_path(value: str) -> Path:
    _require(type(value) is str and re.fullmatch(r"/[A-Za-z0-9_./-]+", value) is not None)
    path = Path(value)
    _require(
        path.anchor == "/" and path != Path("/") and str(path) == value and ".." not in path.parts
    )
    return path


def check_daemon_name(value: str) -> str:
    _require(
        type(value) is str and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}", value) is not None
    )
    return value


def fresh_identity(path: Path, *, client: bool) -> tuple[int, ...]:
    canonical_path(str(path))
    _require(os.geteuid() == os.getegid() == _HOST)
    fd = os.open("/", _FLAGS)
    try:
        for part in path.parent.parts[1:]:
            parent = os.fstat(fd)
            _require(parent.st_uid in (0, _HOST))
            _require(
                not parent.st_mode & 0o022
                or (parent.st_uid == 0 and bool(parent.st_mode & stat.S_ISVTX))
            )
            child = os.open(part, _FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        parent = os.fstat(fd)
        i = os.stat(path.name, dir_fd=fd, follow_symlinks=False)
        mode = stat.S_IMODE(i.st_mode)
        _require(i.st_nlink == 1)
        private = (parent.st_uid, parent.st_gid, stat.S_IMODE(parent.st_mode)) == (
            _HOST,
            _HOST,
            0o700,
        )
        if client:
            _require(stat.S_ISREG(i.st_mode) and mode in {0o700, 0o755})
            _require(
                (private and (i.st_uid, i.st_gid) == (_HOST, _HOST))
                or (
                    i.st_uid == i.st_gid == parent.st_uid == 0
                    and not parent.st_mode & 0o022
                    and mode == 0o755
                )
            )
        else:
            _require(private and i.st_uid == i.st_gid == _HOST and stat.S_ISSOCK(i.st_mode))
            _require(mode in {0o600, 0o660, 0o1660})
        return i.st_dev, i.st_ino, i.st_uid, i.st_gid, i.st_mode, i.st_ctime_ns
    finally:
        os.close(fd)


def capture_fresh_docker(client: Path, socket: Path, daemon_name: str | None = None) -> dict:
    """Capture at creation. Expect this host's name unless explicitly configured.

    Never infer a name from the daemon being attested, including on first connect.
    """
    return {
        "client": str(client),
        "socket": str(socket),
        "daemon_name": check_daemon_name(gethostname() if daemon_name is None else daemon_name),
        "client_identity": list(fresh_identity(client, client=True)),
        "socket_identity": list(fresh_identity(socket, client=False)),
    }

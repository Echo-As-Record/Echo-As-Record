"""Evidence for a fresh generation born without a device exchange. Never adopt an existing store."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
from pathlib import Path

PROFILE = "account-purge-v1"
ENV = "EAR_API_LIFECYCLE_PROFILE"
CONFIG = Path("/ear-c32/api-config")
DIRECTORY = Path("/ear-c32/directory")
GENESIS = "device-never.json"
TWIN = ".device-never.json"
ACTIVE = "purge-admitted.json"


def _need(ok):
    if not ok:
        raise ValueError("unverified fresh device-free generation")


def initialize(config_dir: Path, directory_dir: Path) -> None:
    """Exclusive genesis before bootstrap. Caller maps ownership; never repair partial state."""
    for root in (config_dir, directory_dir):
        _need(root == root.resolve(strict=True) and root.is_dir())
        _need(stat.S_IMODE(root.stat().st_mode) == 0o700)
    _need(config_dir != directory_dir and not any(directory_dir.iterdir()))
    _need({x.name for x in config_dir.iterdir()} <= {"api.json"})
    d = directory_dir.stat()
    data = json.dumps(
        {
            "version": 1,
            "profile": PROFILE,
            "generation": secrets.token_hex(32),
            "directory_id": [d.st_dev, d.st_ino],
        },
        sort_keys=True,
    ).encode("ascii")
    for root, name in ((config_dir, GENESIS), (directory_dir, TWIN)):
        fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        try:
            with os.fdopen(
                os.open(
                    name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o400, dir_fd=fd
                ),
                "wb",
            ) as out:
                os.fchmod(out.fileno(), 0o400)
                out.write(data)
                out.flush()
                os.fsync(out.fileno())
            os.fsync(fd)
        finally:
            os.close(fd)


def marked(directory: Path) -> bool:
    try:
        (directory / TWIN).lstat()
    except FileNotFoundError:
        return False
    return True  # Includes malformed/symlink markers; never adopt them.


def _readonly(path: Path) -> bool:
    return bool(os.statvfs(path).f_flag & os.ST_RDONLY)


def _read(root: Path, name: str) -> bytes:
    _need(root == root.resolve(strict=True))
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        parent = os.fstat(fd)
        _need(parent.st_uid == os.geteuid() and stat.S_IMODE(parent.st_mode) == 0o700)
        with os.fdopen(
            os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd), "rb"
        ) as stream:
            before = os.fstat(stream.fileno())
            _need(
                stat.S_ISREG(before.st_mode)
                and before.st_nlink == 1
                and before.st_uid == os.geteuid()
                and stat.S_IMODE(before.st_mode) == 0o400
                and 0 < before.st_size <= 512
            )
            data = stream.read(513)
            after = os.stat(name, dir_fd=fd, follow_symlinks=False)
            _need(
                os.path.samestat(before, after)
                and before.st_ctime_ns == after.st_ctime_ns
                and len(data) == before.st_size
                and os.path.samestat(parent, root.stat())
            )
            return data
    finally:
        os.close(fd)


def genesis(*, admitted: bool) -> bytes:
    _need(os.environ.get(ENV) == PROFILE and os.environ.get("EAR_API_ACCOUNT_PURGE") == "1")
    _need(
        all(
            k not in os.environ
            for k in (
                "EAR_API_DEVICE_EXCHANGE_CONFIG",
                "EAR_API_DEVICE_SOCKET_CONFIG",
                "EAR_API_DEVICE_MODULE_DIR",
                "EAR_API_DEVICE_REWRITTEN_INGRESS",
            )
        )
    )
    _need(_readonly(CONFIG))
    data = _read(CONFIG, GENESIS)
    _need(data == _read(DIRECTORY, TWIN))
    d = DIRECTORY.stat()
    obj = json.loads(data)
    _need(
        type(obj) is dict
        and set(obj) == {"version", "profile", "generation", "directory_id"}
        and type(obj["version"]) is int
        and obj["version"] == 1
        and obj["profile"] == PROFILE
        and isinstance(obj["generation"], str)
        and re.fullmatch("[0-9a-f]{64}", obj["generation"])
        and type(obj["directory_id"]) is list
        and all(type(i) is int for i in obj["directory_id"])
        and obj["directory_id"] == [d.st_dev, d.st_ino]
    )
    if admitted:
        _need(data == _read(CONFIG, ACTIVE))
    return data


def enabled() -> bool:
    try:
        genesis(admitted=True)
        return True
    except (OSError, ValueError):
        return False


def result(logical: str, physical: str, revision: int, action: str, proof: str | None) -> dict:
    from ear_api.account_directory import AccountDirectory

    with AccountDirectory(DIRECTORY / "accounts.json").purge_guard(
        logical, physical, revision
    ) as granted:
        _need(granted)
        # Bind to identities, not revision: explicit retry advances the same account ticket.
        digest = hashlib.sha256(
            genesis(admitted=True)
            + b"\0"
            + logical.encode("ascii")
            + b"\0"
            + physical.encode("ascii")
        ).hexdigest()
        if action == "capture" and proof is None:
            return {"proof": digest}
        _need(action in ("absent", "remove") and proof == digest)
        return {"absent" if action == "absent" else "removed": True}

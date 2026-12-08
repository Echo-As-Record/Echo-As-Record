"""Host-issued lifecycle markers. Only the original device-free profile can attest absence."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
from pathlib import Path

PROFILE = "account-purge-v1"
MANAGED = "account-purge-earlink-v1"
ENV = "EAR_API_LIFECYCLE_PROFILE"
MODULE = Path("/ear-c32/api-run/device-module")
SOCKET = Path("/ear-c32/device-rpc/worker.sock")
CLIENT = "device-socket.json"
CONFIG = Path("/ear-c32/api-config")
DIRECTORY = Path("/ear-c32/directory")
GENESIS = "device-never.json"
TWIN = ".device-never.json"
ACTIVE = "purge-admitted.json"


def _need(ok):
    if not ok:
        raise ValueError("unverified account lifecycle generation")


def _marker(directory: Path, profile: str, generation: str) -> bytes:
    _need(profile in (PROFILE, MANAGED) and re.fullmatch("[0-9a-f]{64}", generation))
    d = directory.stat()
    return json.dumps(
        {
            "version": 1,
            "profile": profile,
            "generation": generation,
            "directory_id": [d.st_dev, d.st_ino],
        },
        sort_keys=True,
    ).encode("ascii")


def initialize(config_dir: Path, directory_dir: Path, *, profile: str = PROFILE) -> None:
    """Exclusive genesis before bootstrap. Caller maps ownership; never repair partial state."""
    for root in (config_dir, directory_dir):
        _need(root == root.resolve(strict=True) and root.is_dir())
        _need(stat.S_IMODE(root.stat().st_mode) == 0o700)
    _need(config_dir != directory_dir and not any(directory_dir.iterdir()))
    _need({x.name for x in config_dir.iterdir()} <= {"api.json"})
    data = _marker(directory_dir, profile, secrets.token_hex(32))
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


def migrate(config_dir: Path, directory_dir: Path, *, old_generation: str, new_generation: str):
    """Offline host entry only; no HTTP path. The host must fence all old writers."""
    from ear_api.device_lifecycle_migration import transition

    transition(config_dir, directory_dir, old_generation, new_generation)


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


def worker_generation(directory: Path, generation: str) -> bool:
    """Read only the worker's own directory bind, under the caller's directory lock."""
    try:
        return _read(directory, TWIN) == _marker(directory, MANAGED, generation)
    except (OSError, ValueError):
        return False


def genesis(*, admitted: bool) -> bytes:
    profile = os.environ.get(ENV)
    _need(profile in (PROFILE, MANAGED) and os.environ.get("EAR_API_ACCOUNT_PURGE") == "1")
    managed = profile == MANAGED
    _need(
        "EAR_API_DEVICE_EXCHANGE_CONFIG" not in os.environ
        and "EAR_API_DEVICE_REWRITTEN_INGRESS" not in os.environ
        and os.environ.get("EAR_API_DEVICE_SOCKET_CONFIG")
        == (str(CONFIG / CLIENT) if managed else None)
        and os.environ.get("EAR_API_DEVICE_MODULE_DIR") == (str(MODULE) if managed else None)
    )
    _need(_readonly(CONFIG))
    data = _read(CONFIG, GENESIS)
    _need(data == _read(DIRECTORY, TWIN))
    obj = json.loads(data)
    generation = obj.get("generation") if isinstance(obj, dict) else None
    if not isinstance(generation, str) or profile is None:
        raise ValueError("unverified account lifecycle generation")
    _need(data == _marker(DIRECTORY, profile, generation))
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
        _need(granted and os.environ.get(ENV) == PROFILE)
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

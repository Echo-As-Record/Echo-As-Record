"""Private claim binding and verified image transitions under the daemon's exclusive lock."""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import socket
import stat
from pathlib import Path

import backend

CLAIMS = backend.POOL / ".claims"


def encode(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":")).encode()


def check_claim(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch("[a-f0-9]{24}", value):
        raise ValueError("invalid claim")
    return value


def grant_payload(claim: str, grant: object) -> bytes:
    check_claim(claim)
    if not isinstance(grant, dict) or set(grant) != {
        "database",
        "password",
        "writer",
        "broker",
        "port",
    }:
        raise ValueError("invalid grant fields")
    if (
        grant["database"] != f"ear_c32_{claim}"
        or type(grant["port"]) is not int
        or not 1024 <= grant["port"] <= 65535
    ):
        raise ValueError("invalid grant target")
    for key in ("writer", "password", "broker"):
        if not isinstance(grant[key], str) or not re.fullmatch("[A-Za-z0-9_-]{43}", grant[key]):
            raise ValueError("invalid grant token")
    if len({grant["password"], grant["writer"], grant["broker"]}) != 3:
        raise ValueError("aliased grant credentials")
    return encode(grant)


class ImageError(PermissionError):
    """Image verification failed; never include a path in supervisor diagnostics."""


def runtime_digest(root: Path) -> str:
    """Hash the root-owned service image, excluding only the two reserved mount points."""
    result = hashlib.sha256()

    def visit(directory):
        for path in sorted(directory.iterdir()):
            if directory == root and path.name in {"state", "grants"}:
                continue
            info = path.lstat()
            if info.st_uid != 0 or info.st_mode & 0o6022:
                raise ImageError("untrusted runtime image")
            result.update(
                os.fsencode(path.relative_to(root)) + b"\0" + str(info.st_mode).encode() + b"\0"
            )
            if stat.S_ISDIR(info.st_mode):
                visit(path)
            elif stat.S_ISREG(info.st_mode):
                with path.open("rb") as stream:
                    result.update(hashlib.file_digest(stream, "sha256").digest())
            else:
                raise ImageError("non-regular runtime image entry")

    visit(root)
    return result.hexdigest()


def _sync(path: Path) -> None:
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _same_uid(uid: int, *, pidfd: int | None = None) -> None:
    """Short trusted helper. Never grant the daemon DAC_OVERRIDE, DAC_READ_SEARCH or KILL."""
    root = backend._root(uid) if pidfd is not None else backend._service_root(uid)
    libc = ctypes.CDLL(None, use_errno=True)
    pid = os.fork()
    if pid:
        if os.waitpid(pid, 0) != (pid, 0):
            raise PermissionError("private service helper failed")
        return
    try:
        with open(os.devnull, "r+b", buffering=0) as null:
            for fd in range(3):
                os.dup2(null.fileno(), fd)
        if pidfd is not None:
            os.dup2(pidfd, 3)
        if libc.close_range(4 if pidfd is not None else 3, ctypes.c_uint(-1), 0):
            os._exit(121)
        os.chroot(root)
        os.chdir("/")
        os.setgroups([])
        os.setresgid(uid, uid, uid)
        os.setresuid(uid, uid, uid)
        if pidfd is not None:
            signal.pidfd_send_signal(3, signal.SIGKILL)
        else:
            # Never follow a tenant-selected path, and never open/interpret a SQLite file.
            folder = Path("/state/journal")
            backend._check(folder, uid, uid, stat.S_IFDIR | 0o700)
            journal = folder / "journal.sqlite3"
            backend._check(journal, uid, uid, stat.S_IFREG | 0o600)
            if journal.lstat().st_size == 0:
                os._exit(122)
            for name in backend._SERVICE_NAMES:
                path = Path("/state") / name
                if os.path.lexists(path):
                    backend._check(path, uid, uid, stat.S_IFSOCK | 0o606)
                    remove_stale(path)
        os._exit(0)
    except BaseException:
        os._exit(123)


def terminate_owned(uid: int, pidfd: int) -> None:
    _same_uid(uid, pidfd=pidfd)


def remove_stale(path: Path) -> None:
    """Call only for a validated, exclusively owned UNIX socket with no active writer."""
    before = path.lstat()
    with socket.socket(socket.AF_UNIX) as probe:
        probe.settimeout(0.2)
        try:
            probe.connect(str(path))
        except ConnectionRefusedError:
            if os.path.samestat(before, path.lstat()):
                path.unlink()
                return
    raise PermissionError("socket is not proven stale")


def _publish(receipt: Path, value: dict) -> None:
    draft = CLAIMS / (".receipt-" + secrets.token_hex(16))
    fd = os.open(draft, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        stream.write(encode(value))
        stream.flush()
        os.fsync(fd)
    os.replace(draft, receipt)
    _sync(CLAIMS)


def _transfer(source: Path, destination: Path) -> None:
    # Both parents are root-owned and exclusively locked. Never descend into,
    # rename or replace the two persistent account directories.
    for item in sorted(source.iterdir()):
        if item.name in {"state", "grants"}:
            continue
        dest = destination / item.name
        if item.is_symlink() or item.lstat().st_uid != 0 or os.path.lexists(dest):
            raise ImageError("unsafe program transition")
        item.rename(dest)
        _sync(source)
        _sync(destination)


def _upgrade(root: Path, receipt: Path, old: dict, new: dict, transition: str | None) -> None:
    # No active lease. Persist intent before changing the old program. Every
    # rename is same-volume and retries move only the remaining top-level entries.
    if transition is None:
        if runtime_digest(root) != old["image_sha256"]:
            raise ImageError("changed installed service")
        transition = secrets.token_hex(16)
        stage = CLAIMS / (".program-" + transition)
        stage.mkdir(mode=0o700)
        (stage / "previous").mkdir(mode=0o700)
        shutil.copytree(backend.TEMPLATE, stage / "incoming")
        if runtime_digest(stage / "incoming") != new["image_sha256"]:
            raise ImageError("incomplete incoming service")
        _sync(stage)
        _publish(receipt, old | {"transition": transition, "target": new["image_sha256"]})
    else:
        stage = CLAIMS / (".program-" + transition)
    backend._check(stage, 0, 0, stat.S_IFDIR | 0o700)
    previous = stage / "previous"
    incoming = stage / "incoming"
    installing = stage / "installing"
    backend._check(previous, 0, 0, stat.S_IFDIR | 0o700)
    if os.path.lexists(incoming):
        if (
            incoming.is_symlink()
            or os.path.lexists(installing)
            or runtime_digest(incoming) != new["image_sha256"]
        ):
            raise ImageError("unsafe staging area")
        _transfer(root, previous)
        if runtime_digest(previous) != old["image_sha256"]:
            raise ImageError("unverified previous image")
        incoming.rename(installing)
        _sync(stage)
    if installing.is_symlink() or runtime_digest(previous) != old["image_sha256"]:
        raise ImageError("invalid program transition")
    _transfer(installing, root)
    if runtime_digest(root) != new["image_sha256"]:
        raise ImageError("incomplete program transition")
    _publish(receipt, new)


def bind(claim: str, grant: object, resume: bool, image: str) -> int:
    """No replacement on missing journal, changed binding, unknown outcome or partial state."""
    payload = grant_payload(claim, grant)
    if type(resume) is not bool:
        raise ValueError("invalid resume choice")
    receipt = CLAIMS / claim
    common = {
        "version": 1,
        "claim": claim,
        "grant_sha256": hashlib.sha256(payload).hexdigest(),
        "image_sha256": image,
    }
    if os.path.lexists(receipt):
        backend._check(receipt, 0, 0, stat.S_IFREG | 0o600)
        if receipt.stat().st_size > 1024:
            raise ValueError("invalid receipt size")
        raw = receipt.read_bytes()
        saved = json.loads(raw)
        uid = saved["uid"]
        prior = saved["image_sha256"]
        if (
            type(uid) is not int
            or not isinstance(prior, str)
            or not re.fullmatch("[a-f0-9]{64}", prior)
        ):
            raise PermissionError("invalid installed service")
        new = common | {"uid": uid}
        old = new | {"image_sha256": prior}
        expected = old
        transition = saved.get("transition")
        if transition is not None:
            if (
                not isinstance(transition, str)
                or not re.fullmatch("[a-f0-9]{32}", transition)
                or prior == image
            ):
                raise PermissionError("invalid service transition")
            expected = old | {"transition": transition, "target": image}
        if not secrets.compare_digest(raw, encode(expected)):
            raise PermissionError("claim binding mismatch")
        backend.verify_lane(uid, payload)
        root = backend._service_root(uid)
        _same_uid(uid)
        if prior != image:
            if not resume:
                raise PermissionError("only verified existing accounts may upgrade")
            _upgrade(root, receipt, old, new, transition)
        if runtime_digest(root) != image:
            raise ImageError("service release mismatch")
        for name in backend._GRANT_NAMES:
            path = root / "grants" / name
            if os.path.lexists(path):
                backend._check(path, 0, uid, stat.S_IFSOCK | 0o620)
                remove_stale(path)
        return uid
    if resume:
        raise PermissionError("missing claim receipt")
    # Reserve the exact claim durably before issuing an ID. A crash before receipt
    # completion leaves a partial file that cannot be interpreted as a fresh claim.
    fd = os.open(receipt, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as stream:
        _sync(CLAIMS)
        uid = backend.allocate_service()
        backend.install_lane(uid, payload)
        root = backend._service_root(uid)
        if runtime_digest(root) != image:
            raise ImageError("incomplete service image")
        _sync(root)
        stream.write(encode(common | {"uid": uid}))
        stream.flush()
        os.fsync(fd)
    return uid

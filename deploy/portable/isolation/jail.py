"""Trusted Linux supervisor interface, not a Web/worker-supplied sandbox manifest."""

from __future__ import annotations

import errno
import os
import re
import stat
import subprocess
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from .policy import filter_fd


@dataclass(frozen=True)
class Lane:
    rootfs: Path  # release-built, verified, contains NO secrets or service sockets
    state: Path  # exclusively owned by this service in this lane, not by the whole account
    secrets: tuple[tuple[str, Path], ...] = ()  # exact private files, read-only
    endpoints: tuple[tuple[str, Path], ...] = ()  # authenticated, dedicated Unix listeners


def _trusted_path(path: Path) -> None:
    if not path.is_absolute() or path == Path("/") or path.resolve(strict=True) != path:
        raise ValueError("noncanonical sandbox source")
    for parent in path.parents:
        s = parent.stat()
        if s.st_uid not in (0, os.getuid()) or (
            s.st_mode & 0o022 and not (s.st_uid == 0 and s.st_mode & stat.S_ISVTX)
        ):
            raise ValueError("untrusted sandbox source parent")


def _mount_targets():
    # Mountinfo escapes e.g. spaces as octal; a recursive bind must never import an
    # unexpected nested host mount. The trusted supervisor owns mount topology at launch.
    with Path("/proc/self/mountinfo").open("rb") as f:
        for line in f:
            path = re.sub(rb"\\([0-7]{3})", lambda m: bytes([int(m[1], 8)]), line.split()[4])
            yield Path(os.fsdecode(path))


def _pin(stack: ExitStack, path: Path, kind: int, *, private: bool) -> str:
    _trusted_path(path)
    fd = os.open(path, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC)
    stack.callback(os.close, fd)
    s = os.fstat(fd)
    owners = (os.getuid(),) if private else (os.getuid(), 0)
    if stat.S_IFMT(s.st_mode) != kind or s.st_uid not in owners:
        raise ValueError("sandbox source type or ownership mismatch")
    if private:
        if stat.S_IMODE(path.parent.stat().st_mode) != 0o700:
            raise ValueError("private source requires private parent")
        if kind != stat.S_IFSOCK and stat.S_IMODE(s.st_mode) != (
            0o700 if kind == stat.S_IFDIR else 0o600
        ):
            raise ValueError("unsafe lane permissions")
        if kind != stat.S_IFDIR and s.st_nlink != 1:
            raise ValueError("private source must not have aliases")
    elif s.st_mode & 0o022:
        raise ValueError("writable release root")
    return str(fd)


def start_worker(helper: Path, lane: Lane, argv: tuple[str, ...]) -> subprocess.Popen:
    """Start a supervised worker, never retry outside the jail. A PID is NOT readiness.

    The trusted publisher supplies the verified rootfs and disjoint tenant-resource bindings;
    neither paths, args nor the helper come from a user request. Secrets belong in files.
    Worker diagnostics cannot write to an inherited terminal, pipe or caller log descriptor.
    """
    if os.getuid() == 0 or os.getuid() != os.geteuid() or os.getgid() != os.getegid():
        raise ValueError("worker supervisor must be unprivileged")
    if not argv or not argv[0].startswith("/"):
        raise ValueError("absolute worker executable required")
    _trusted_path(helper)
    st = helper.stat()
    if (
        not stat.S_ISREG(st.st_mode)
        or st.st_uid not in (0, os.getuid())
        or st.st_mode & (stat.S_ISUID | stat.S_ISGID | 0o022)
    ):
        raise ValueError("untrusted bubblewrap helper")
    try:
        os.getxattr(helper, "security.capability")
    except OSError as exc:
        if exc.errno not in (errno.ENODATA, errno.EOPNOTSUPP):
            raise
    else:
        raise ValueError("file-capability helper not allowed")
    sources = [lane.rootfs, lane.state, *(p for _, p in (*lane.secrets, *lane.endpoints))]
    if any(
        a.is_relative_to(b) for i, a in enumerate(sources) for j, b in enumerate(sources) if i != j
    ):
        raise ValueError("sandbox sources overlap")
    if any(t != p and t.is_relative_to(p) for t in _mount_targets() for p in sources[:2]):
        raise ValueError("unexpected nested source mount")
    for name in ("state", "grants", "tmp"):
        target = lane.rootfs / name
        if not stat.S_ISDIR(target.lstat().st_mode) or any(target.iterdir()):
            raise ValueError("release requires empty mount points")
    args = [
        str(helper),
        "--unshare-user",
        "--disable-userns",
        "--assert-userns-disabled",
        "--unshare-ipc",
        "--unshare-pid",
        "--unshare-net",
        "--unshare-uts",
        "--unshare-cgroup",
        "--cap-drop",
        "ALL",
        "--new-session",
        "--die-with-parent",
        "--clearenv",
        "--setenv",
        "HOME",
        "/state",
        "--setenv",
        "TMPDIR",
        "/tmp",
        "--hostname",
        "ear-worker",
    ]
    with ExitStack() as stack:
        root = _pin(stack, lane.rootfs, stat.S_IFDIR, private=False)
        state = _pin(stack, lane.state, stat.S_IFDIR, private=True)
        fds = [int(root), int(state)]
        args.extend(
            [
                "--ro-bind-fd",
                root,
                "/",
                "--bind-fd",
                state,
                "/state",
                "--size",
                "1048576",
                "--tmpfs",
                "/grants",
            ]
        )
        names: set[str] = set()
        for grants, kind in ((lane.secrets, stat.S_IFREG), (lane.endpoints, stat.S_IFSOCK)):
            for name, src in grants:
                if not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", name) or name in {".", ".."} | names:
                    raise ValueError("invalid or duplicate grant name")
                names.add(name)
                fd = _pin(stack, src, kind, private=True)
                fds.append(int(fd))
                args.extend(["--ro-bind-fd", fd, f"/grants/{name}"])
        sec = stack.enter_context(filter_fd())
        fds.append(sec)
        args.extend(
            [
                "--remount-ro",
                "/grants",
                "--size",
                "16777216",
                "--tmpfs",
                "/tmp",
                "--chdir",
                "/state",
                "--seccomp",
                str(sec),
                "--",
                *argv,
            ]
        )
        return subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env={},
            cwd="/",
            close_fds=True,
            pass_fds=tuple(fds),
            umask=0o077,
        )

"""Private Linux lifecycle events, not a sink for process output or secrets."""

import fcntl
import os
import re
import stat
import sys
import time
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path

_NAME = "events.log"
_LEVELS = ("info", "warning", "error")
_LOCK_TIMEOUT = 2.0
_MAX_LINE = 8192


def _mount(fd: int) -> int:
    # A bind mount of another private file also passes mode and link checks.
    for line in Path(f"/proc/self/fdinfo/{fd}").read_text().splitlines():
        if line.startswith("mnt_id:"):
            return int(line.split()[1])
    raise ValueError("event log mount identity unavailable")


def _name(index: int) -> str:
    return f"{_NAME}.{index}" if index else _NAME


def _check(info: os.stat_result) -> None:
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_nlink != 1
    ):
        raise ValueError("unsafe event log file")


@contextmanager
def _snapshot(directory: Path, *, write: bool):
    # Each operation gets its own open file description, including in threads.
    # The lock belongs to the directory, never the inode being rotated away.
    with ExitStack() as stack:
        root = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
        stack.callback(os.close, root)
        deadline = time.monotonic() + _LOCK_TIMEOUT
        while True:
            try:
                mode = fcntl.LOCK_EX if write else fcntl.LOCK_SH
                fcntl.flock(root, mode | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("event log directory busy") from None
                time.sleep(0.01)
        info = os.fstat(root)
        if (
            info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o700
            or directory.resolve(strict=True) != directory.absolute()
            or not os.path.samestat(info, directory.lstat())
        ):
            raise ValueError("unsafe event log directory")
        mount = _mount(root)
        files = {}
        for name in os.listdir(root):
            match = re.fullmatch(r"events\.log(?:\.([1-9][0-9]*))?", name)
            if not match:
                continue
            index = int(match[1] or 0)
            before = os.stat(name, dir_fd=root, follow_symlinks=False)
            _check(before)
            flags = os.O_APPEND | os.O_WRONLY if write and not index else os.O_RDONLY
            fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY, dir_fd=root)
            stack.callback(os.close, fd)
            current = os.fstat(fd)
            _check(current)
            if not os.path.samestat(before, current) or _mount(fd) != mount:
                raise ValueError("event log identity changed")
            files[index] = (fd, current)
        if not write:
            # Readers use pinned inodes and snapshot lengths. Never block a
            # service writing events while the CLI waits for stdout to drain.
            fcntl.flock(root, fcntl.LOCK_UN)
        yield root, files


class EventLog:
    """keep_files counts the active file. Callers supply only safe short messages."""

    def __init__(self, directory: Path, max_size_mb: int, keep_files: int, level: str):
        if any(type(n) is not int or n < 1 for n in (max_size_mb, keep_files)):
            raise ValueError("invalid event log limits")
        self.directory = directory
        self.limit = max_size_mb * 1024 * 1024
        self.keep = keep_files
        self.threshold = _LEVELS.index(level)

    def write(self, message: str, level: str = "info") -> None:
        if _LEVELS.index(level) < self.threshold:
            return
        if not message or not message.isprintable() or len(message.encode()) > 4096:
            raise ValueError("event must be one short printable line")
        with _snapshot(self.directory, write=True) as (root, files), ExitStack() as stack:
            stamp = datetime.now(UTC).isoformat(timespec="milliseconds")
            line = f"{stamp} {level.upper()} {message}\n".encode()
            rotate = 0 in files and files[0][1].st_size + len(line) > self.limit
            for index in sorted(files, reverse=True):
                if index + int(rotate) >= self.keep:
                    os.unlink(_name(index), dir_fd=root)
                elif rotate:
                    os.rename(_name(index), _name(index + 1), src_dir_fd=root, dst_dir_fd=root)
            if rotate or 0 not in files:
                flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                fd = os.open(_NAME, flags, 0o600, dir_fd=root)
                stack.callback(os.close, fd)
                _check(os.fstat(fd))
            else:
                fd = files[0][0]
            previous_size = os.fstat(fd).st_size
            if os.write(fd, line) != len(line):
                # A short append (e.g. disk full) must not corrupt the next event.
                os.ftruncate(fd, previous_size)
                raise OSError("short event log write")
            os.fsync(fd)
            os.fsync(root)


def _tail_start(files, tail: int) -> tuple[int, int]:
    """Find a line boundary backwards, without buffering entire archives."""
    for i in range(len(files) - 1, -1, -1):
        fd, info = files[i]
        pos = info.st_size
        if tail == 0:
            return i, pos
        while pos:
            size = min(pos, 65536)
            pos -= size
            block = os.pread(fd, size, pos)
            if len(block) != size:
                raise ValueError("truncated event log")
            count = block.count(b"\n")
            if count > tail:
                return i, pos + len(block.rsplit(b"\n", tail + 1)[0]) + 1
            tail -= count
    return 0, 0


def _emit(fd: int, offset: int, end: int) -> None:
    with os.fdopen(fd, "rb", closefd=False) as stream:
        stream.seek(offset)
        while offset < end:
            raw = stream.readline(min(end - offset, _MAX_LINE))
            if not raw.endswith(b"\n"):
                raise ValueError("incomplete or oversized event log line")
            line = raw[:-1].decode()
            if not line.isprintable():
                raise ValueError("invalid event log line")
            print(line)
            offset += len(raw)


def show(directory: Path, tail: int, follow: bool) -> None:
    """Follow across restarts and rotations, limited to history still retained."""
    if type(tail) is not int or tail < 0:
        raise ValueError("invalid event log tail")
    first = True
    cursor = None
    with ExitStack() as pin:
        while True:
            with _snapshot(directory, write=False) as (_, snapshot):
                files = [snapshot[i] for i in sorted(snapshot, reverse=True)]
                start, offset = _tail_start(files, tail) if first else (0, 0)
                if cursor is not None:
                    for i, (_, info) in enumerate(files):
                        if os.path.samestat(info, cursor) and info.st_size >= cursor.st_size:
                            start, offset = i, cursor.st_size
                            break
                for fd, info in files[start:]:
                    _emit(fd, offset, info.st_size)
                    offset = 0
                sys.stdout.flush()
                if not follow:
                    return
                first = False
                if files:
                    # Pin only the last inode between polls to prevent inode reuse.
                    pin.close()
                    fd, cursor = files[-1]
                    pin.callback(os.close, os.dup(fd))
            time.sleep(0.25)

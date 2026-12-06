"""Protected local JSON file I/O shared by API settings stores."""

from __future__ import annotations

import fcntl
import os
import secrets
import stat
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path

from ear_api.directory_primitives import GatewayError
from ear_api.interaction_paths import _directory, _private

_FLAGS = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


class PrivateSettingsFile:
    """Read/replace under a shared directory lock; participating writers must cooperate."""

    def __init__(
        self, path: Path, limit: int, unavailable: str, *, trusted_parents: bool = False
    ) -> None:
        self.path = path
        self._limit, self._unavailable = limit, unavailable
        self._trusted_parents = trusted_parents

    @contextmanager
    def locked(self, *, write: bool) -> Iterator[int]:
        with ExitStack() as stack:
            try:
                if not self.path.name:
                    raise ValueError("invalid settings path")
                # This directory and mount must remain stable under operator control.
                directory = stack.enter_context(
                    _directory(self.path.parent, trusted_parents=self._trusted_parents)
                )
                if not _private(os.fstat(directory)):
                    raise ValueError("settings directory must be owner private")
            except (OSError, ValueError):
                raise GatewayError(503, self._unavailable) from None
            try:
                operation = fcntl.LOCK_EX if write else fcntl.LOCK_SH
                deadline = time.monotonic() + 1
                while True:
                    try:
                        fcntl.flock(directory, operation | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(0.01)
                yield directory
            except OSError:
                raise GatewayError(503, self._unavailable) from None

    def read(self, directory: int) -> bytes | None:
        try:
            fd = os.open(self.path.name, os.O_RDONLY | _FLAGS, dir_fd=directory)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as handle:
            before = os.fstat(fd)
            if (
                not stat.S_ISREG(before.st_mode)
                or before.st_uid != os.geteuid()
                or stat.S_IMODE(before.st_mode) != 0o600
                or before.st_nlink != 1
                or before.st_size > self._limit
            ):
                raise OSError("unsafe settings file")
            data = handle.read(self._limit + 1)
            after = os.fstat(fd)
            if len(data) != before.st_size or (
                before.st_size,
                before.st_mtime_ns,
                before.st_ctime_ns,
            ) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns):
                raise OSError("settings changed during read")
        return data

    def write(self, directory: int, data: bytes) -> None:
        if len(data) > self._limit:
            raise OSError("settings file capacity")
        temporary = ".ear-settings-" + secrets.token_hex(16) + ".tmp"
        fd = os.open(
            temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _FLAGS, 0o600, dir_fd=directory
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                os.fchmod(fd, 0o600)
                handle.write(data)
                handle.flush()
                os.fsync(fd)
            os.replace(temporary, self.path.name, src_dir_fd=directory, dst_dir_fd=directory)
            # Caller must reread after an uncertain durability failure.
            os.fsync(directory)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=directory)

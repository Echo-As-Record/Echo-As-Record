"""Publish a worker's ephemeral readiness marker to its provisioned directory."""

from __future__ import annotations

import errno
import os
import secrets
import stat
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

# On platforms with a search-only flag, traversing need not grant directory listing.
_SEARCH = getattr(os, "O_SEARCH", getattr(os, "O_PATH", os.O_RDONLY))
_DIRECTORY_FLAGS = _SEARCH | os.O_DIRECTORY | os.O_NOFOLLOW
_READY = "ready"


@contextmanager
def _open_directory(path: Path) -> Iterator[int]:
    fd = os.open("/", _DIRECTORY_FLAGS)
    try:
        # Walk from the real root without following links, including in ancestors.
        for part in path.parts[1:]:
            try:
                child = os.open(part, _DIRECTORY_FLAGS, dir_fd=fd)
            except OSError as exc:
                if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                    raise ValueError(
                        "runtime_directory must be an existing directory without symlinks"
                    ) from exc
                raise
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def validate_runtime_directory(path: Path, module_id: str) -> None:
    if not isinstance(path, Path) or path.anchor != "/" or ".." in path.parts:
        raise ValueError("runtime_directory must be an absolute canonical Path")
    if path.name != module_id:
        raise ValueError("runtime_directory leaf must match the authenticated module ID")
    with _open_directory(path):
        pass


def publish_ready(path: Path) -> None:
    with _open_directory(path) as directory:
        try:
            info = os.stat(_READY, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("runtime ready marker must be a regular file, not a symlink")

        temporary = f".ready.{secrets.token_hex(16)}"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        try:
            try:
                # Set the mode independently of the process umask; no content is written.
                os.fchmod(fd, 0o644)
                os.utime(fd, None)
            finally:
                os.close(fd)
            # Both names are relative to the same open directory; no target is followed.
            os.replace(temporary, _READY, src_dir_fd=directory, dst_dir_fd=directory)
        except BaseException:
            with suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=directory)
            raise

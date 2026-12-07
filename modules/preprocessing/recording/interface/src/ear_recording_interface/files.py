"""No-follow checks shared by the legacy locator and native recording intake."""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager


class AudioAccessError(Exception):
    def __init__(self) -> None:
        super().__init__("音频定位安全检查失败；检查只读根目录、媒体类型及文件元数据")


# 不回退扫描所有文件。未知格式需明确评审后加入；不打开同目录 ASR/JSON 等。
AUDIO_SUFFIXES = {
    "audio/mp4": frozenset({".m4a", ".mp4"}),
    "audio/mpeg": frozenset({".mp3"}),
    "audio/wav": frozenset({".wav"}),
    "audio/x-wav": frozenset({".wav"}),
    "audio/flac": frozenset({".flac"}),
    "audio/ogg": frozenset({".ogg", ".opus"}),
    "audio/aac": frozenset({".aac"}),
    "audio/webm": frozenset({".webm"}),
}


def same_file(a: os.stat_result, b: os.stat_result) -> bool:
    return (a.st_dev, a.st_ino, a.st_mode) == (b.st_dev, b.st_ino, b.st_mode)


@contextmanager
def open_directory(
    name: str,
    parent: int | None = None,
    chain: list[tuple[int | None, str, int]] | None = None,
) -> Iterator[int | None]:
    """No-follow open; close even when the post-open identity check fails."""
    fd = None
    added = False
    try:
        try:
            before = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if stat.S_ISDIR(before.st_mode):
                fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                if not same_file(before, os.fstat(fd)):
                    raise AudioAccessError()
        except (FileNotFoundError, NotADirectoryError):
            if fd is not None:
                os.close(fd)
                fd = None
        if fd is not None and chain is not None:
            chain.append((parent, name, fd))
            added = True
        yield fd
    finally:
        if added:
            assert chain is not None
            chain.pop()
        if fd is not None:
            os.close(fd)


def check_chain(chain: list[tuple[int | None, str, int]]) -> None:
    """Detect detached/replaced ancestors before reading; not a filesystem lock."""
    for parent, name, fd in chain:
        linked = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if not same_file(linked, os.fstat(fd)):
            raise AudioAccessError()


def file_signature(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def sha256_fd(fd: int, size: int) -> str | None:
    h = hashlib.sha256()
    read = 0
    while block := os.read(fd, min(1 << 20, size - read + 1)):
        read += len(block)
        if read > size:
            return None
        h.update(block)
    return h.hexdigest() if read == size else None

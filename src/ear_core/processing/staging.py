"""单次执行的候选序列。匿名暂存，完成前不可见，不重放、不跨尝试复用。"""

import hashlib
import json
from collections.abc import Callable, Iterator
from pathlib import Path
from tempfile import TemporaryFile
from typing import Any, BinaryIO, cast
from uuid import UUID

MAX_RECORD = 512 * 1024
MAX_ROWS = 4096
MAX_BYTES = 8 * 1024 * 1024
MAX_CONTENT = 16 * 1024 * 1024

type Row = dict[str, Any]


class Candidates:
    """由执行上下文串行写入。仅长度和完整性摘要常驻内存。"""

    def __init__(self, claim_id: UUID, runtime: Path):
        if not runtime.is_absolute():
            raise OSError("expected private module runtime directory")
        self.claim_id = claim_id
        self._runtime = runtime
        self._file: BinaryIO | None = None
        self._entries: list[tuple[int, bytes]] = []
        self._size = 0
        self._content = 0
        self._sealed = False
        self._closed = False

    @property
    def count(self) -> int:
        return len(self._entries)

    def append(self, record: Row, validate: Callable[[Row], int]) -> None:
        if self._closed or self._sealed or self.count >= MAX_ROWS:
            raise ValueError("closed stream or too many records")
        data = json.dumps(
            record, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode()
        if len(data) > MAX_RECORD or self._size + len(data) > MAX_BYTES:
            raise ValueError("candidate quota exceeded")
        content = validate(record)
        if self._content + content > MAX_CONTENT:
            raise ValueError("rendered content quota exceeded")
        if self._file is None:
            self._file = TemporaryFile(mode="w+b", dir=self._runtime, buffering=0)  # noqa: SIM115
        if self._file.write(data) != len(data):
            raise OSError("short staging write")
        self._entries.append((len(data), hashlib.sha256(data).digest()))
        self._size += len(data)
        self._content += content

    def seal(self) -> None:
        if self._closed or self._sealed:
            raise ValueError("closed candidate stream")
        self._sealed = True

    def records(self, claim_id: UUID) -> Iterator[Row]:
        if self._closed or not self._sealed or claim_id != self.claim_id:
            raise ValueError("not sealed for this attempt")
        file = self._file
        if file is None:
            return
        file.seek(0)
        for size, digest in self._entries:
            data = file.read(size)
            if len(data) != size or hashlib.sha256(data).digest() != digest:
                raise OSError("invalid staging contents")
            yield cast(Row, json.loads(data))
        if file.read(1):
            raise OSError("extra staging contents")

    def close(self) -> None:
        self._closed = True
        if self._file is not None:
            self._file.close()

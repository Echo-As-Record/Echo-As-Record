"""一次领取的私有候选。仅索引和回执常驻内存，不在磁盘上留下可恢复路径。"""

import hashlib
import json
import secrets
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryFile
from typing import Any, BinaryIO, cast
from uuid import UUID

BLOCK_BYTES = 512 * 1024
BLOCK_ROWS = 100
MAX_BLOCKS = 128
MAX_ROWS = 4096
MAX_BYTES = 8 * 1024 * 1024
MAX_CONTENT = 16 * 1024 * 1024

type Rows = list[dict[str, Any]]


@dataclass(frozen=True)
class Block:
    size: int
    count: int
    digest: bytes
    receipt: str


class Candidates:
    """由 TaskContext 的锁串行调用。任何写入或复核错误都必须终止整个尝试。"""

    def __init__(self, claim_id: UUID, runtime: Path):
        if not runtime.is_absolute():
            raise OSError("expected private module runtime directory")
        self.claim_id = claim_id
        self._runtime = runtime
        self._file: BinaryIO | None = None
        self._blocks: list[Block] = []
        self._size = 0
        self._count = 0
        self._content = 0
        self._sealed = False
        self._closed = False

    @property
    def count(self) -> int:
        return self._count

    def append(
        self, index: object, rows: Rows, validate: Callable[[Rows], int]
    ) -> Block:
        if (
            self._closed
            or self._sealed
            or type(index) is not int
            or not 0 <= index <= len(self._blocks)
            or index >= MAX_BLOCKS
            or not 0 < len(rows) <= BLOCK_ROWS
        ):
            raise ValueError("invalid block sequence or size")
        # 只忽略 JSON 对象的键顺序；数组顺序、数字表示和布尔值不同均不能视作重放。
        data = json.dumps(
            rows,
            ensure_ascii=False,
            sort_keys=True,
            allow_nan=False,
            separators=(",", ":"),
        ).encode()
        if len(data) > BLOCK_BYTES:
            raise ValueError("block too large")
        digest = hashlib.sha256(data).digest()
        if index < len(self._blocks):
            prior = self._blocks[index]
            if prior.digest != digest:
                raise ValueError("conflicting block replay")
            return prior
        if self._size + len(data) > MAX_BYTES or self.count + len(rows) > MAX_ROWS:
            raise ValueError("attempt quota exceeded")
        content = validate(rows)
        if self._content + content > MAX_CONTENT:
            raise ValueError("rendered content quota exceeded")
        if self._file is None:
            # 文件跨多次 RPC 存活，由 TaskLane.dispatch 的 finally 在最后一次 I/O 退出后关闭。
            self._file = TemporaryFile(mode="w+b", dir=self._runtime, buffering=0)  # noqa: SIM115
        if self._file.write(data) != len(data):
            raise OSError("short staging write")
        block = Block(len(data), len(rows), digest, secrets.token_hex(32))
        self._blocks.append(block)
        self._size += block.size
        self._count += block.count
        self._content += content
        return block

    def seal(self, chunks: int, count: int, receipt: str) -> None:
        if (
            self._closed
            or self._sealed
            or not self._blocks
            or type(chunks) is not int
            or chunks != len(self._blocks)
            or type(count) is not int
            or count != self.count
            or receipt != self._blocks[-1].receipt
        ):
            raise ValueError("incomplete or mismatched staging receipt")
        self._sealed = True

    def batches(self, claim_id: UUID) -> Iterator[Rows]:
        # 发布事务逐块复核长度和摘要；不能把截断、替换或读失败解释为候选结束。
        file = self._file
        if (
            self._closed
            or not self._sealed
            or file is None
            or claim_id != self.claim_id
        ):
            raise ValueError("not sealed for this attempt")
        file.seek(0)
        for block in self._blocks:
            data = file.read(block.size)
            if len(data) != block.size or hashlib.sha256(data).digest() != block.digest:
                raise OSError("invalid staging contents")
            yield cast(Rows, json.loads(data))
        if file.read(1):
            raise OSError("extra staging contents")

    def close(self) -> None:
        self._closed = True
        if self._file is not None:
            self._file.close()

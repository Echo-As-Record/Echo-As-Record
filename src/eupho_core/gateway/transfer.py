"""对一个已选绑定交付有界字节流。不跨业务操作复用 Pipe。"""

import asyncio
import hashlib
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass

from pydantic import Field
from tenon_sdk import Pipe, RpcError

from src.tenon_rpc import Link, Rejected

from ..modules.models import StrictModel

MAX_BLOB = 10_000_000
MAX_METADATA = 256 * 1024


class FileInfo(StrictModel):
    size: int = Field(ge=0, le=MAX_BLOB)
    media_type: str = Field(
        pattern=r"^[a-zA-Z0-9][a-zA-Z0-9.+_-]{0,63}/[a-zA-Z0-9][a-zA-Z0-9.+_-]{0,127}$"
    )
    sha256: str = Field(pattern="^[0-9a-f]{64}$")


@dataclass(frozen=True, slots=True)
class Attachment:
    info: FileInfo
    data: bytes


@asynccontextmanager
async def offer(link: Link, binding: str, direction: str) -> AsyncGenerator[Pipe]:
    pipe = await link.create_pipe(binding, direction)
    try:
        yield pipe
    except BaseException:
        # 已领取的 pipe 不能撤回。先唤醒对端；撤回只清理尚未被领取的 offer。
        pipe.close()
        with suppress(Rejected, RpcError, ConnectionError, TimeoutError, ValueError):
            async with asyncio.timeout(1):
                await link.cancel_pipe(pipe.pipe_id)
        raise
    finally:
        pipe.close()


async def receive(pipe: Pipe, size: int, sha256: str) -> bytes:
    data = bytearray()
    digest = hashlib.sha256()
    while True:
        async with asyncio.timeout(5):
            chunk = await pipe.read(min(65536, size + 1 - len(data)))
        if not chunk:
            break
        if len(data) + len(chunk) > size:
            raise ValueError("long transfer")
        data.extend(chunk)
        digest.update(chunk)
    if len(data) != size or digest.hexdigest() != sha256:
        raise ValueError("incomplete transfer")
    return bytes(data)

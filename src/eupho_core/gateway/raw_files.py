"""Context 原件传输：App 提议 Pipe，Core 只在父调用有效期内领取和使用。"""

import asyncio
import hashlib
import hmac
import time
from collections.abc import Awaitable, Callable
from contextlib import ExitStack, closing
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from tenon_sdk import Pipe, RpcError

from src.tenon_rpc import Link, Rejected

from ..admin_settings import read_settings
from ..common import Identifier
from ..database import Database
from ..http.errors import CONTENT_TOO_LARGE, ApiError
from ..modules.models import Object
from ..processing.context import blocking
from ..processing.runtime import ProcessorRuntime
from ..raw_data.models import Capture
from ..raw_data.ranges import select_range
from ..raw_data.storage import chunks, get_record, incoming, verified_file

type Recheck = Callable[[], Awaitable[None]]
_BLOCK = 1024 * 1024


class _FileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pipe_id: str = Field(min_length=1, max_length=512, pattern=r"^\S+$")


class OpenRawData(_FileRequest):
    raw_data_id: Identifier
    range: str | None = None


class PutRawData(_FileRequest):
    metadata: Object

    @field_validator("metadata")
    @classmethod
    def no_source(cls, value: Object) -> Object:
        if {"source_type", "source_id", "capture_device_id"}.intersection(value):
            raise ValueError("来源由 Core 分配")
        return value

    def capture(self, db: Database, subject: UUID) -> Capture:
        # 沿用分区创建时刻，用独立域派生随机位。不能把私有 subject 写进公共采集字段。
        key = hmac.digest(
            db.cursor_key, b"eupho.raw.app.v1\0" + subject.bytes, "sha256"
        )
        source = UUID(bytes=subject.bytes[:6] + key[:10], version=7)
        try:
            return Capture.model_validate(
                self.metadata
                | {
                    "source_type": "app",
                    "source_id": source,
                    "capture_device_id": source,
                }
            )
        except ValidationError:
            raise Rejected("invalid-input") from None


async def _download(
    db: Database, user: int, request: OpenRawData, pipe: Pipe, recheck: Recheck
) -> Object:
    row = await blocking(lambda: get_record(db, user, request.raw_data_id))
    span = select_range(request.range, row.file_size_bytes)
    digest = hashlib.sha256()
    # 关闭文件时不把 Pipe 的 BrokenPipeError 或超时误报成已存原件损坏。
    with closing(ExitStack()) as stack:
        stream = await blocking(lambda: stack.enter_context(verified_file(db, row)))
        blocks = chunks(stream, span)
        while chunk := await blocking(lambda: next(blocks, None)):
            await recheck()
            async with asyncio.timeout(5):
                await pipe.write(chunk)
            digest.update(chunk)
    return {
        "raw_data_id": str(row.id),
        "file_size_bytes": row.file_size_bytes,
        "offset": span.start,
        "size": span.size,
        "sha256": digest.hexdigest(),
    }


async def _upload(
    db: Database,
    user: int,
    runtime: ProcessorRuntime | None,
    data: Capture,
    limit: int,
    pipe: Pipe,
    recheck: Recheck,
) -> Object:
    with ExitStack() as stack:
        staged = await blocking(lambda: stack.enter_context(incoming(db, data, limit)))
        buffer = bytearray()
        while True:
            remaining = data.file_size_bytes - staged.size - len(buffer)
            async with asyncio.timeout(5):
                chunk = await pipe.read(min(65536, remaining + 1))
            buffer.extend(chunk)
            if len(buffer) >= _BLOCK or len(chunk) > remaining or not chunk:
                await blocking(lambda: staged.write(bytes(buffer)))
                buffer.clear()
            if not chunk:
                break
        pipe.close()
        await recheck()
        on_create = runtime.on_upload() if runtime else None
        receipt, _ = await blocking(lambda: staged.save(user, on_create))
    return receipt.model_dump(mode="json")


async def transfer(
    db: Database,
    user: int,
    runtime: ProcessorRuntime | None,
    request: OpenRawData | PutRawData,
    recheck: Recheck,
    *,
    link: Link | None,
    caller: Object,
    version: str,
    subject: UUID,
    deadline: float,
) -> Object:
    if link is None:
        raise Rejected("service-unavailable")
    if deadline <= time.monotonic():
        raise Rejected("interrupted")
    try:
        async with asyncio.timeout(deadline - time.monotonic()):
            data = None
            limit = 0
            if isinstance(request, PutRawData):
                data = request.capture(db, subject)
                limit = (await blocking(lambda: read_settings(db))).max_upload_bytes
                if data.file_size_bytes > limit:
                    raise ApiError(CONTENT_TOO_LARGE)
            with await link.accept_pipe(
                request.pipe_id,
                caller=caller,
                service="eupho.context",
                version=version,
                direction="receive" if isinstance(request, OpenRawData) else "send",
            ) as pipe:
                await recheck()
                if isinstance(request, OpenRawData):
                    work = _download(db, user, request, pipe, recheck)
                else:
                    assert data is not None
                    work = _upload(db, user, runtime, data, limit, pipe, recheck)
                # 宿主交付 FD 后不再管撤权。即使对端停读、停写，也要复查并中断。
                job = asyncio.create_task(work)
                try:
                    while not job.done():
                        _, pending = await asyncio.wait({job}, timeout=0.1)
                        if pending:
                            await recheck()
                    result = job.result()
                finally:
                    pipe.close()
                    if not job.done():
                        job.cancel()
                    await asyncio.gather(job, return_exceptions=True)
            await recheck()
            return result
    except RpcError, OSError, ValueError:
        raise Rejected("interrupted") from None

"""原始数据 HTTP 边界：先鉴权，再读取 multipart，不解析原件内容。"""

from collections.abc import Iterator
from typing import IO, Annotated

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import StreamingResponse
from pydantic import ValidationError
from python_multipart.multipart import parse_options_header
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData, UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from ..auth import ActiveDatabase, CurrentUser
from ..common import Identifier
from ..event_query import INVALID_CURSOR, INVALID_TIME_RANGE
from ..http.errors import (
    BAD_REQUEST,
    CONTENT_TOO_LARGE,
    NOT_FOUND,
    UNAUTHORIZED,
    UNSUPPORTED_MEDIA_TYPE,
    VALIDATION_ERROR,
    ApiError,
    ErrorDefinition,
    problem_responses,
)
from .models import Capture, RawData, RawPage, Receipt
from .query import RawQuery, list_raw_data
from .storage import (
    CONFLICT,
    HASH_MISMATCH,
    SIZE_MISMATCH,
    UNAVAILABLE,
    get_record,
    save,
    verified_file,
)

ID_MISMATCH = ErrorDefinition("raw-data-id-mismatch", "路径与采集字段的 ID 不一致", 422)
router = APIRouter(prefix="/raw-data", tags=["原始数据"])
_COMMON = (UNAUTHORIZED, VALIDATION_ERROR)


class _UploadParser(MultiPartParser):
    # Starlette 默认对非法 UTF-8 回退到 Latin-1，会悄悄改变采集说明。
    complete = False
    header_bytes = 0
    file_bytes = 0

    def __init__(self, request: Request, max_upload_bytes: int) -> None:
        super().__init__(
            request.headers,
            request.stream(),
            max_fields=1,
            max_files=1,
            max_part_size=65536,
        )
        self.max_upload_bytes = max_upload_bytes

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        part = self._current_part
        if part.file is not None:
            self.file_bytes += end - start
            if self.file_bytes > self.max_upload_bytes:
                raise ApiError(CONTENT_TOO_LARGE)
        elif len(part.data) + end - start > self.max_part_size:
            raise ApiError(CONTENT_TOO_LARGE)
        super().on_part_data(data, start, end)

    def on_part_end(self) -> None:
        part = self._current_part
        if part.file is None:
            self.items.append((part.field_name, part.data.decode("utf-8")))
        else:
            super().on_part_end()

    def on_header_field(self, data: bytes, start: int, end: int) -> None:
        self._count_headers(end - start)
        super().on_header_field(data, start, end)

    def on_header_value(self, data: bytes, start: int, end: int) -> None:
        self._count_headers(end - start)
        super().on_header_value(data, start, end)

    def _count_headers(self, size: int) -> None:
        self.header_bytes += size
        if self.header_bytes > 16384:
            raise ApiError(CONTENT_TOO_LARGE)

    def on_end(self) -> None:
        self.complete = True

    async def parse(self) -> FormData:
        form = await super().parse()
        if not self.complete:
            # 流被截断时，最后一个文件还没加入 form，单独关闭 form 会遗漏它。
            for stream in self._files_to_close_on_error:
                stream.close()
            raise ApiError(BAD_REQUEST)
        return form


async def _parse_form(request: Request, max_upload_bytes: int) -> FormData:
    content_type, params = parse_options_header(request.headers.get("content-type"))
    if content_type.lower() != b"multipart/form-data":
        raise ApiError(UNSUPPORTED_MEDIA_TYPE)
    if (
        not 1 <= len(params.get(b"boundary", b"")) <= 70
        or params.get(b"charset", b"utf-8").lower() != b"utf-8"
    ):
        raise ApiError(BAD_REQUEST)
    parser = _UploadParser(request, max_upload_bytes)
    try:
        return await parser.parse()
    except MultiPartException, ValueError:
        raise ApiError(BAD_REQUEST) from None


def _capture(metadata: str) -> Capture:
    try:
        return Capture.model_validate_json(metadata)
    except ValidationError as exc:
        errors = [
            {**item, "loc": ("body", "metadata", *item["loc"])}
            for item in exc.errors(include_input=False, include_url=False)
        ]
        raise RequestValidationError(errors) from None


_UPLOAD_SCHEMA = {
    "type": "object",
    "required": ["metadata", "file"],
    "additionalProperties": False,
    "properties": {
        "metadata": {
            "type": "string",
            "contentMediaType": "application/json",
            "contentSchema": Capture.model_json_schema(),
            "description": "UTF-8 JSON 文本字段，不带 filename，含全部 14 个采集字段，id 与路径一致。",
        },
        "file": {
            "type": "string",
            "format": "binary",
            "description": "原始文件字节，带 filename",
        },
    },
}


@router.put(
    "/{raw_data_id}",
    summary="保存一份原始数据",
    status_code=201,
    response_description="新建并持久化的副本回执",
    responses={
        **problem_responses(
            *_COMMON,
            BAD_REQUEST,
            CONFLICT,
            CONTENT_TOO_LARGE,
            UNSUPPORTED_MEDIA_TYPE,
            ID_MISMATCH,
            SIZE_MISMATCH,
            HASH_MISMATCH,
            UNAVAILABLE,
        ),
        200: {
            "model": Receipt,
            "description": "相同副本已存在且通过复核，返回首次回执",
        },
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"multipart/form-data": {"schema": _UPLOAD_SCHEMA}},
        }
    },
)
async def upload(
    request: Request,
    response: Response,
    raw_data_id: Identifier,
    db: ActiveDatabase,
    user: CurrentUser,
) -> Receipt:
    """仅当前账号。metadata 为 JSON 字符串，file 为二进制，顺序不限。超时可原样重试。
    metadata 最多 64 KiB。文件默认上限 512 MiB，按请求开始时的实例设置执行；整个请求最多再加 128 KiB。
    仅 normal 模式下匹配的 201/200 回执证明服务器已保存。409 不覆盖，422 请核对原件和采集字段。
    """
    max_upload_bytes: int = request.state.admin_settings.max_upload_bytes
    form = await _parse_form(request, max_upload_bytes)
    try:
        metadata, file = form.get("metadata"), form.get("file")
        if not isinstance(metadata, str) or not isinstance(file, UploadFile):
            raise ApiError(BAD_REQUEST)
        data = _capture(metadata)
        if data.id != raw_data_id:
            raise ApiError(ID_MISMATCH)
        live = request.app.state.on_upload
        receipt, created = await run_in_threadpool(
            save,
            db,
            user.id,
            data,
            file.file,
            max_upload_bytes=max_upload_bytes,
            on_create=live() if live else None,
        )
        response.status_code = 201 if created else 200
        return receipt
    finally:
        await form.close()


@router.get(
    "",
    summary="查询原始数据列表",
    response_description="按条件匹配的当前页和下一页游标",
    responses=problem_responses(*_COMMON, INVALID_CURSOR, INVALID_TIME_RANGE),
)
def browse(
    query: Annotated[RawQuery, Query()], db: ActiveDatabase, user: CurrentUser
) -> RawPage:
    """当前账号的事件时间范围 [start, end)，默认按起点倒序。可重试，翻页保持条件不变；不用于增量同步。"""
    return list_raw_data(db, user.id, query)


@router.get(
    "/{raw_data_id}",
    summary="获取原始数据详情",
    response_description="采集字段和当前副本信息",
    responses=problem_responses(*_COMMON, NOT_FOUND),
)
def detail(raw_data_id: Identifier, db: ActiveDatabase, user: CurrentUser) -> RawData:
    """只读，可安全重试。其他账号的副本与不存在的副本均返回 404。"""
    return get_record(db, user.id, raw_data_id)


def _download_file(
    raw_data_id: Identifier, db: ActiveDatabase, user: CurrentUser
) -> Iterator[tuple[RawData, IO[bytes]]]:
    record = get_record(db, user.id, raw_data_id)
    # 请求作用域的依赖在响应结束或客户端断开后关闭文件。
    with verified_file(db, record) as stream:
        yield record, stream


def _chunks(stream: IO[bytes]) -> Iterator[bytes]:
    while chunk := stream.read(1024 * 1024):
        yield chunk


@router.get(
    "/{raw_data_id}/file",
    summary="下载原始文件",
    response_class=StreamingResponse,
    responses={
        **problem_responses(*_COMMON, NOT_FOUND, UNAVAILABLE),
        200: {
            "description": "原始文件，按采集声明的媒体类型下载，未知时 application/octet-stream",
            "content": {"*/*": {"schema": {"type": "string", "format": "binary"}}},
        },
    },
)
def download(
    file: Annotated[
        tuple[RawData, IO[bytes]], Depends(_download_file, scope="request")
    ],
) -> StreamingResponse:
    """仅当前账号。返回完整附件，可从头重试；客户端仍需按详情核对文件大小和 SHA-256。"""
    record, stream = file
    return StreamingResponse(
        _chunks(stream),
        headers={
            "Content-Type": record.media_type or "application/octet-stream",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Content-Disposition": f'attachment; filename="{record.id}"',
            "Content-Length": str(record.file_size_bytes),
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )

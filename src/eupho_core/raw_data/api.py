"""原始数据 HTTP 边界：先鉴权，再读取 multipart，不解析原件内容。"""

from collections.abc import Iterator
from typing import IO, Annotated

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import StreamingResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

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
    problem_response,
    problem_responses,
)
from ..http.multipart import parse_form
from .models import Capture, RawData, RawPage, Receipt
from .query import RawQuery, list_raw_data
from .ranges import UNSATISFIABLE, select_range
from .storage import (
    CONFLICT,
    HASH_MISMATCH,
    SIZE_MISMATCH,
    UNAVAILABLE,
    chunks,
    get_record,
    save,
    verified_file,
)

ID_MISMATCH = ErrorDefinition("raw-data-id-mismatch", "路径与采集字段的 ID 不一致", 422)
router = APIRouter(prefix="/raw-data", tags=["原始数据"])
_COMMON = (UNAUTHORIZED, VALIDATION_ERROR)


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
    form = await parse_form(request, max_upload_bytes)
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


_BINARY = {"*/*": {"schema": {"type": "string", "format": "binary"}}}
_ACCEPT = {"Accept-Ranges": {"schema": {"type": "string", "const": "bytes"}}}
_PARTIAL = {**_ACCEPT, "Content-Range": {"schema": {"type": "string"}}}


@router.get(
    "/{raw_data_id}/file",
    summary="下载原始文件",
    response_class=StreamingResponse,
    responses={
        **problem_responses(*_COMMON, NOT_FOUND, UNAVAILABLE),
        200: {
            "description": "原始文件，按采集声明的媒体类型下载，未知时 application/octet-stream",
            "content": _BINARY,
            "headers": _ACCEPT,
        },
        206: {"description": "单个字节范围", "content": _BINARY, "headers": _PARTIAL},
        416: {**problem_responses(UNSATISFIABLE)[416], "headers": _PARTIAL},
    },
)
def download(
    request: Request,
    file: Annotated[
        tuple[RawData, IO[bytes]], Depends(_download_file, scope="request")
    ],
    byte_range: Annotated[
        str | None,
        Header(
            alias="Range",
            description="单个字节范围，如 bytes=0-99、bytes=100- 或 bytes=-50",
        ),
    ] = None,
) -> Response:
    """仅当前账号。完整下载返回 200，单范围返回 206，重复、无效或不可满足的范围返回 416。
    不提供 If-Range 校验器；带 If-Range 时返回完整附件。重组后须按详情核对文件大小和 SHA-256。
    """
    record, stream = file
    size = record.file_size_bytes
    if "if-range" in request.headers:
        byte_range = None
    try:
        if byte_range is not None and len(request.headers.getlist("range")) != 1:
            raise ApiError(UNSATISFIABLE)
        span = select_range(byte_range, size)
    except ApiError as exc:
        response = problem_response(exc.definition)
        response.headers["Accept-Ranges"] = "bytes"
        response.headers["Content-Range"] = f"bytes */{size}"
        return response
    headers = {
        "Accept-Ranges": "bytes",
        "Content-Type": record.media_type or "application/octet-stream",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "Content-Disposition": f'attachment; filename="{record.id}"',
        "Content-Length": str(span.size),
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }
    if byte_range is not None:
        headers["Content-Range"] = f"bytes {span.start}-{span.stop - 1}/{size}"
    return StreamingResponse(
        chunks(stream, span),
        status_code=206 if byte_range is not None else 200,
        headers=headers,
    )

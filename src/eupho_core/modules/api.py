"""受认证的 Web Bundle 与业务网关。"""

import asyncio
import hashlib
import json
from collections.abc import AsyncGenerator, Awaitable, Callable
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from pydantic import JsonValue, RootModel, ValidationError
from starlette.datastructures import UploadFile

from ..auth import CurrentUser, SessionDigest
from ..gateway.calls import (
    APP_ERROR,
    BAD_RESULT,
    BUSY,
    CONFLICT,
    NOT_EXPORTED,
    REUSE,
    RUNNING,
    TIMEOUT,
    Gateway,
)
from ..gateway.transfer import MAX_BLOB, MAX_METADATA, Attachment, FileInfo
from ..http.errors import (
    BAD_REQUEST,
    CONTENT_TOO_LARGE,
    INVALID_JSON,
    NOT_FOUND,
    UNAUTHORIZED,
    UNSUPPORTED_MEDIA_TYPE,
    VALIDATION_ERROR,
    ApiError,
    problem_responses,
)
from ..http.multipart import parse_form
from .access import DENIED, DISABLED, STALE_APP, UNAVAILABLE
from .models import AppCall, AppRevision, ModuleName, Object, Variant

_READ = (UNAUTHORIZED, NOT_FOUND, VALIDATION_ERROR)
_WRITE = (*_READ, BAD_REQUEST, CONTENT_TOO_LARGE, INVALID_JSON, UNSUPPORTED_MEDIA_TYPE)
_BINARY = {"schema": {"type": "string", "format": "binary"}}
_SCHEMA = {"$ref": "#/components/schemas/AppCall"}
_BODY = {
    "requestBody": {
        "required": True,
        "content": {
            "application/json": {"schema": _SCHEMA},
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["metadata", "file"],
                    "additionalProperties": False,
                    "properties": {
                        "metadata": {
                            "type": "string",
                            "contentMediaType": "application/json",
                            "contentSchema": _SCHEMA,
                            "description": "UTF-8 JSON 文本，无 filename",
                        },
                        "file": _BINARY["schema"],
                    },
                },
                "encoding": {"metadata": {"contentType": "application/json"}},
            },
        },
    }
}


class BusinessObject(RootModel[dict[str, JsonValue]]):
    """已部署应用的 JSON 对象，字段由其服务契约定义。"""


def _parse(raw: bytes) -> object:
    def unique(pairs: list[tuple[str, object]]) -> Object:
        value = dict(pairs)
        if len(pairs) != len(value):
            raise ValueError("duplicate key")
        return value

    if len(raw) > MAX_METADATA:
        raise ApiError(CONTENT_TOO_LARGE)
    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique)
    except ValueError, RecursionError:
        raise ApiError(INVALID_JSON) from None


async def strict_body(request: Request) -> None:
    if (
        request.headers.get("content-type", "").partition(";")[0].strip().lower()
        != "application/json"
    ):
        raise ApiError(UNSUPPORTED_MEDIA_TYPE)
    _parse(await request.body())


def _decode(raw: bytes) -> AppCall:
    try:
        return AppCall.model_validate(_parse(raw))
    except ValueError, RecursionError:
        raise ApiError(VALIDATION_ERROR) from None


async def _request(request: Request) -> tuple[AppCall, Attachment | None]:
    mime = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if mime == "application/json":
        return _decode(await request.body()), None
    if mime != "multipart/form-data":
        raise ApiError(UNSUPPORTED_MEDIA_TYPE)
    form = await parse_form(request, MAX_BLOB, MAX_METADATA)
    try:
        meta, upload = form.get("metadata"), form.get("file")
        if not isinstance(meta, str) or not isinstance(upload, UploadFile):
            raise ApiError(BAD_REQUEST)
        call = _decode(meta.encode())
        data = await upload.read(MAX_BLOB + 1)
        if len(data) > MAX_BLOB:
            raise ApiError(CONTENT_TOO_LARGE)
        try:
            info = FileInfo(
                size=len(data),
                media_type=upload.content_type or "application/octet-stream",
                sha256=hashlib.sha256(data).hexdigest(),
            )
        except ValidationError:
            raise ApiError(UNSUPPORTED_MEDIA_TYPE) from None
        return call, Attachment(info, data)
    finally:
        await form.close()


def build_app_router(gateway: Gateway | None) -> APIRouter:
    router = APIRouter(tags=["功能模块与应用"])
    transfers = asyncio.Semaphore(4)

    async def transfer_slot() -> AsyncGenerator[Callable[[], Awaitable[None]]]:
        # request 作用域的 yield 在响应发送完成（或客户端断开）后才释放名额。
        reserved = False

        async def reserve() -> None:
            nonlocal reserved
            if not reserved:
                if transfers.locked():
                    raise ApiError(BUSY)
                await transfers.acquire()
                reserved = True

        try:
            yield reserve
        finally:
            if reserved:
                transfers.release()

    @router.get(
        "/modules/{module_id}/frontends/{app_revision}/{entry}",
        summary="获取当前已启用应用的完整静态 ZIP",
        response_class=Response,
        response_description="当前入口的原始 ZIP 字节",
        responses={
            **problem_responses(*_READ, DISABLED, STALE_APP, UNAVAILABLE),
            200: {"content": {"application/zip": _BINARY}},
        },
    )
    async def bundle(
        module_id: ModuleName,
        app_revision: AppRevision,
        entry: Variant,
        user: CurrentUser,
        session: SessionDigest,
    ) -> Response:
        """宿主应核对目录中的长度及 SHA-256。入口无效或修订变化时不得改投其他入口。"""
        if not gateway:
            raise ApiError(UNAVAILABLE)
        data = await gateway.directory.resource(
            user.id, module_id, app_revision, entry, session
        )
        return Response(
            data,
            media_type="application/zip",
            headers={
                "X-Content-Type-Options": "nosniff",
                "Content-Disposition": "attachment",
            },
        )

    @router.post(
        "/app-calls",
        summary="调用当前应用导出的业务方法",
        response_description="应用业务对象或经验证的二进制正文",
        response_model=BusinessObject,
        openapi_extra=_BODY,
        responses={
            **problem_responses(
                *_WRITE,
                DISABLED,
                DENIED,
                STALE_APP,
                NOT_EXPORTED,
                CONFLICT,
                REUSE,
                RUNNING,
                UNAVAILABLE,
                BAD_RESULT,
                TIMEOUT,
                BUSY,
                APP_ERROR,
            ),
            200: {"content": {"application/octet-stream": _BINARY, "*/*": _BINARY}},
            202: {"model": BusinessObject, "description": "已接手，结果未确认"},
        },
    )
    async def call(
        request: Request,
        response: Response,
        user: CurrentUser,
        session: SessionDigest,
        reserve: Annotated[Callable[[], Awaitable[None]], Depends(transfer_slot)],
    ) -> BusinessObject | Response:
        """业务信封 256 KiB；multipart 含 metadata 和单个 file。response_type=binary 获取完整文件，单向各最多 10 MB。App 错误不触发授权；超时或断开不自动重试。"""
        if not gateway:
            raise ApiError(UNAVAILABLE)
        # 在解析 multipart 之前取得名额；纯 JSON 不能因大文件占用而饿死。
        if (
            request.headers.get("content-type", "").partition(";")[0].strip().lower()
            == "multipart/form-data"
        ):
            await reserve()
        try:
            async with asyncio.timeout(30):
                data, attachment = await _request(request)
        except TimeoutError:
            raise ApiError(TIMEOUT) from None
        if data.response_type == "binary":
            await reserve()
        status, body = await gateway.forward(user.id, session, data, attachment)
        if isinstance(body, Attachment):
            return Response(
                body.data,
                headers={
                    "Content-Type": body.info.media_type,
                    "Content-Disposition": "attachment",
                    "X-Content-Type-Options": "nosniff",
                    "Eupho-Content-SHA256": body.info.sha256,
                },
            )
        response.status_code = status
        return BusinessObject(body)

    return router

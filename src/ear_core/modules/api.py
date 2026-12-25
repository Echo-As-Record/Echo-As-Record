"""受认证的在线应用资源与业务网关。"""

import json
from typing import Literal

from fastapi import APIRouter, Request, Response
from pydantic import JsonValue, RootModel

from ..auth import CurrentUser, SessionDigest
from ..common import Identifier
from ..gateway.calls import (
    BAD_RESULT,
    BUSY,
    CONFLICT,
    NOT_EXPORTED,
    REUSE,
    RUNNING,
    TIMEOUT,
    Gateway,
)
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
from .access import (
    DENIED,
    DISABLED,
    STALE_APP,
    STALE_POLICY,
    UNAVAILABLE,
)
from .models import AppCall, ModuleName

_READ = (UNAUTHORIZED, NOT_FOUND, VALIDATION_ERROR)
_WRITE = (*_READ, BAD_REQUEST, CONTENT_TOO_LARGE, INVALID_JSON, UNSUPPORTED_MEDIA_TYPE)


class BusinessObject(RootModel[dict[str, JsonValue]]):
    """已部署应用的 JSON 对象，字段由其服务契约定义。"""


async def strict_body(request: Request) -> None:
    if (
        request.headers.get("content-type", "").partition(";")[0].strip().lower()
        != "application/json"
    ):
        raise ApiError(UNSUPPORTED_MEDIA_TYPE)

    def unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
        value = dict(pairs)
        if len(value) != len(pairs):
            raise ValueError
        return value

    try:
        json.loads((await request.body()).decode("utf-8"), object_pairs_hook=unique)
    except ValueError, RecursionError:
        raise ApiError(INVALID_JSON) from None


def build_app_router(gateway: Gateway | None) -> APIRouter:
    router = APIRouter(tags=["功能模块与应用"])

    @router.get(
        "/modules/{module_id}/resources/{app_revision}/{key}",
        summary="获取当前绑定的应用资源",
        response_model=BusinessObject,
        response_description="受限页面描述或图标",
        responses={
            **problem_responses(*_READ, DISABLED, STALE_APP, UNAVAILABLE),
            200: {
                "description": "JSON 页面或 PNG 图标",
                "content": {
                    "image/png": {"schema": {"type": "string", "format": "binary"}}
                },
            },
        },
    )
    async def asset(
        module_id: ModuleName,
        app_revision: Identifier,
        key: Literal["default", "desktop", "phone", "icon"],
        user: CurrentUser,
    ) -> BusinessObject | Response:
        """图标可在启用前查看，页面需要启用。不读取客户端指定的文件路径。修订变化时重读目录。"""
        if not gateway:
            raise ApiError(UNAVAILABLE)
        data = await gateway.directory.resource(user.id, module_id, app_revision, key)
        if isinstance(data, bytes):
            return Response(
                data,
                media_type="image/png",
                headers={"X-Content-Type-Options": "nosniff"},
            )
        return BusinessObject(data)

    @router.post(
        "/app-calls",
        summary="调用指定应用已导出的方法",
        response_description="应用返回的业务对象",
        responses={
            **problem_responses(
                *_WRITE,
                DISABLED,
                DENIED,
                STALE_APP,
                STALE_POLICY,
                NOT_EXPORTED,
                CONFLICT,
                REUSE,
                RUNNING,
                UNAVAILABLE,
                BAD_RESULT,
                TIMEOUT,
                BUSY,
            ),
            202: {"model": BusinessObject, "description": "应用已接受任务，未必完成"},
        },
    )
    async def call(
        data: AppCall,
        request: Request,
        response: Response,
        user: CurrentUser,
        session: SessionDigest,
    ) -> BusinessObject:
        """按账号、绑定修订、导出、权限和实际提供者准入。403 可带 permission_request，先核对当前目录再向用户请求授权。结果未知不换 ID 重试。"""
        await strict_body(request)
        if not gateway:
            raise ApiError(UNAVAILABLE)
        status, body = await gateway.forward(user.id, session, data)
        response.status_code = status
        return BusinessObject(body)

    return router

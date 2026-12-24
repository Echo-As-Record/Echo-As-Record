"""受认证的功能模块目录、账号管理、静态快照与业务网关。"""

import asyncio
import json
from typing import Literal

from fastapi import APIRouter, Request, Response
from pydantic import JsonValue, RootModel

from src.tenon_rpc import Link

from ..auth import ActiveDatabase, CurrentUser, SessionDigest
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
from .catalog import (
    DENIED,
    DISABLED,
    STALE_APP,
    STALE_POLICY,
    UNAVAILABLE,
    catalog,
    change_access,
    lookup,
    resource,
)
from .models import AccessChange, AppCall, Directory, Module

_READ = (UNAUTHORIZED, NOT_FOUND, VALIDATION_ERROR)
_WRITE = (*_READ, BAD_REQUEST, CONTENT_TOO_LARGE, INVALID_JSON, UNSUPPORTED_MEDIA_TYPE)


class BusinessObject(RootModel[dict[str, JsonValue]]):
    """已部署应用的 JSON 对象，字段由其服务契约定义。"""


async def _strict_body(request: Request) -> None:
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
    link: Link | None = gateway.link if gateway else None

    @router.get(
        "/modules",
        summary="列出当前账号可见模块",
        response_description="按模块 ID 升序，含未启用项",
        response_model_exclude_none=True,
        responses=problem_responses(UNAUTHORIZED),
    )
    async def modules(db: ActiveDatabase, user: CurrentUser) -> Directory:
        """仅当前账号。启用状态、已授予的权限与运行时可用性互相独立。只读可重试。"""
        rows = await asyncio.to_thread(catalog, db, user.id)
        return Directory(modules=[m.project(link) for m in rows])

    @router.get(
        "/modules/{installation_id}",
        summary="获取安装项及本人授权",
        response_description="目录项与最新策略修订",
        response_model_exclude_none=True,
        responses=problem_responses(*_READ),
    )
    async def module(
        installation_id: Identifier, db: ActiveDatabase, user: CurrentUser
    ) -> Module:
        """只读可重试。重新安装后旧安装身份不再有效。"""
        return (await asyncio.to_thread(lookup, db, user.id, installation_id)).project(
            link
        )

    @router.put(
        "/modules/{installation_id}/access",
        summary="设置本人使用状态与权限",
        response_description="更新后的目录项",
        response_model_exclude_none=True,
        responses=problem_responses(*_WRITE, STALE_POLICY, DENIED),
    )
    async def access(
        installation_id: Identifier,
        change: AccessChange,
        request: Request,
        db: ActiveDatabase,
        user: CurrentUser,
    ) -> Module:
        """应用提交完整授权集合。处理器首次启用同意当前输入，升级新增范围须明确设置 confirm_processor_inputs=true；停用再启用不扩大授权。409 或超时后先重读。"""
        await _strict_body(request)
        return (
            await asyncio.to_thread(change_access, db, user.id, installation_id, change)
        ).project(link)

    @router.get(
        "/modules/{installation_id}/resources/{app_revision}/{key}",
        summary="获取交付快照资源",
        response_model=BusinessObject,
        response_description="受限页面描述或图标",
        responses={
            **problem_responses(*_READ, DISABLED, STALE_APP),
            200: {
                "description": "JSON 页面或 PNG 图标",
                "content": {
                    "image/png": {"schema": {"type": "string", "format": "binary"}}
                },
            },
        },
    )
    def asset(
        installation_id: Identifier,
        app_revision: Identifier,
        key: Literal["default", "desktop", "phone", "icon"],
        db: ActiveDatabase,
        user: CurrentUser,
    ) -> BusinessObject | Response:
        """图标可在启用前查看，页面需要启用。不读取客户端指定的文件路径。修订变化时重读目录。"""
        data = resource(db, user.id, installation_id, app_revision, key)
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
        """按账号、安装、交付、导出、权限和实际提供者准入。403 可带 permission_request，先核对当前目录再向用户请求授权。结果未知不换 ID 重试。"""
        await _strict_body(request)
        if not gateway:
            raise ApiError(UNAVAILABLE)
        status, body = await gateway.forward(user.id, session, data)
        response.status_code = status
        return BusinessObject(body)

    return router

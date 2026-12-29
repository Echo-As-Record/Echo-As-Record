from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Request, Response
from pydantic import UUID7, BaseModel, Field

from . import admin_settings
from .auth import STORAGE_NOT_CONFIGURED, build_auth_router
from .common import API_PREFIX, API_VERSION, SERVER_VERSION
from .data_api import router as data_tools
from .database import Database
from .gateway.calls import Gateway
from .http.errors import EuphoAPI, problem_responses, register_error_handlers
from .http.limits import RequestLimits
from .modules.api import build_app_router
from .modules.catalog import AppDirectory
from .processing.batch import batch_router
from .processing.consents import Admitted, consent_router
from .processing.history_query import stats_router
from .processing.live_api import Lookup, task_router
from .processing.runtime import ProcessorRuntime
from .raw_data.api import router as raw_router
from .records.api import router as record_router

LEGACY_VERSIONS = ("dev0-2", "dev0-1")
MOCK_INSTANCE_ID = UUID("019f24f4-3000-7c9d-8cfe-0c28ea8fbc24")
core = APIRouter(tags=["核心"])


class InfoResponse(BaseModel):
    """客户端在认证前读取的服务信息。"""

    instance_id: UUID7 = Field(
        description="正常模式为持久实例标识；Mock 仅为共享占位值。"
    )
    server_version: str = Field(
        description="服务端软件版本，不用于协议协商。", examples=[SERVER_VERSION]
    )
    api_versions: list[str] = Field(
        description="默认 dev0-3。可选旧通道只含账号、原始数据、记录；dev0-2 另含处理任务。",
        examples=[[API_VERSION]],
    )
    mode: Literal["mock", "normal"] = Field(
        description="mock 仅提供文档，normal 提供真实账号和持久存储。"
    )


@core.get(
    "/info",
    summary="获取服务信息",
    response_description="当前实例、软件版本、协议版本和运行模式",
)
def info(request: Request, response: Response) -> InfoResponse:
    """无需认证，可安全重试。无共同版本或实例不匹配时暂停业务请求，保留本地数据和待上传任务。"""
    response.headers["Cache-Control"] = "no-store"
    db: Database | None = request.app.state.database
    return InfoResponse(
        instance_id=db.instance_id if db else MOCK_INSTANCE_ID,
        server_version=request.app.version,
        api_versions=[API_VERSION, *LEGACY_VERSIONS]
        if request.app.state.legacy_data_api
        else [API_VERSION],
        mode="normal" if db else "mock",
    )


class HealthResponse(BaseModel):
    status: Literal["ok"] = Field(description="服务端状态。")


@core.get("/health/live", summary="健康检查", response_description="服务正常")
def live() -> HealthResponse:
    """无需认证，可安全重试。只检查 HTTP 进程，不探测数据库或文件系统。"""
    return HealthResponse(status="ok")


def create_app(
    db: Database | None,
    gateway: Gateway | None = None,
    runtime: ProcessorRuntime | None = None,
    *,
    legacy_data_api: bool = False,
) -> EuphoAPI:
    service = EuphoAPI(
        responses=problem_responses(),
        title="Eupho 服务端 API",
        description="通过 /info 确认实例和模式。"
        + (
            ""
            if db
            else " 当前为 Mock 文档实例，业务请求返回 503，请勿发送凭据或个人数据。"
        ),
        version=SERVER_VERSION,
    )
    service.state.database = db
    service.state.legacy_data_api = db is not None and legacy_data_api
    service.state.on_upload = runtime.on_upload if runtime else None
    service.add_middleware(RequestLimits, db=db)
    register_error_handlers(service)
    service.include_router(core)
    business = APIRouter(
        prefix=API_PREFIX,
        responses=problem_responses(STORAGE_NOT_CONFIGURED) if not db else {},
    )
    # 旧版共享认证、限流和存储，不向旧端返回新版模块目录或应用契约。
    data = APIRouter()
    data.include_router(build_auth_router())
    data.include_router(raw_router)
    data.include_router(record_router)
    business.include_router(data_tools)
    business.include_router(data)
    business.include_router(admin_settings.router)
    lookup: Lookup = runtime.lookup if runtime else lambda _: None
    snapshot: Admitted = runtime.snapshot if runtime else dict
    tasks = task_router(lookup)
    if service.state.legacy_data_api:
        for version in LEGACY_VERSIONS:
            prefix = f"/api/{version}"
            service.add_middleware(RequestLimits, db=db, prefix=prefix)
            service.include_router(data, prefix=prefix, deprecated=True)
            if version == "dev0-2":
                service.include_router(tasks, prefix=prefix, deprecated=True)
    if db and not gateway:
        gateway = Gateway(db, None, AppDirectory(db, None))
    if gateway is not None and runtime is not None:
        gateway.runtime = runtime
    business.include_router(
        consent_router(snapshot, gateway.directory if gateway else None)
    )
    business.include_router(batch_router(snapshot, lookup))
    business.include_router(stats_router)
    business.include_router(tasks)
    business.include_router(build_app_router(gateway))
    service.include_router(business)
    return service

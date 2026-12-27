import argparse
import sys
import tomllib
from getpass import getpass
from pathlib import Path
from typing import Literal
from uuid import UUID

import psycopg
import uvicorn
from fastapi import APIRouter, Request, Response
from pydantic import UUID7, BaseModel, Field, ValidationError

from .auth import STORAGE_NOT_CONFIGURED, build_auth_router, create_admin
from .common import API_PREFIX, API_VERSION, SERVER_VERSION
from .config import AuthConfig, ServerConfig, describe_config_errors, load_config
from .database import Database, InstanceChanged, open_database
from .gateway.calls import Gateway
from .http.errors import EuphoAPI, problem_responses, register_error_handlers
from .http.limits import RequestLimits
from .modules.api import build_app_router
from .modules.catalog import AppDirectory
from .processing.consents import consent_router
from .processing.live_api import task_router
from .processing.runtime import ProcessorRuntime
from .raw_data.api import router as raw_router
from .records.api import router as record_router

LEGACY_DATA_VERSION = "dev0-1"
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
        description="优先精确匹配 dev0-2。可选过渡版本 dev0-1 仅含账号、原始数据和记录。",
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
        api_versions=[API_VERSION, LEGACY_DATA_VERSION]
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
    auth: AuthConfig,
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
    service.add_middleware(
        RequestLimits, upload_limit=db.max_upload_bytes if db else None
    )
    register_error_handlers(service)
    service.include_router(core)
    business = APIRouter(
        prefix=API_PREFIX,
        responses=problem_responses(STORAGE_NOT_CONFIGURED) if not db else {},
    )
    # 两个前缀只复用同一套基础处理器和认证并发限制。旧前缀永远不挂载应用、授权与任务。
    data = APIRouter()
    data.include_router(build_auth_router(auth))
    data.include_router(raw_router)
    data.include_router(record_router)
    business.include_router(data)
    if service.state.legacy_data_api:
        legacy_prefix = f"/api/{LEGACY_DATA_VERSION}"
        service.add_middleware(
            RequestLimits,
            upload_limit=db.max_upload_bytes if db else None,
            prefix=legacy_prefix,
        )
        service.include_router(data, prefix=legacy_prefix, deprecated=True)
    if db and not gateway:
        gateway = Gateway(db, None, AppDirectory(db, None))
    business.include_router(
        consent_router(
            runtime.snapshot if runtime else dict,
            gateway.directory if gateway else None,
        )
    )
    business.include_router(task_router(runtime.lookup if runtime else lambda _: None))
    business.include_router(build_app_router(gateway))
    service.include_router(business)
    return service


# 直接导入不会加载本机配置、访问数据库或启用业务写入。
app = create_app(None, AuthConfig())


def _init_admin(db: Database) -> None:
    username = input("管理员用户名：")
    password = getpass("密码：")
    if password != getpass("确认密码："):
        raise ValueError("两次密码不一致")
    user = create_admin(db, username, password)
    print(f"管理员已创建，用户编号：{user.id}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="启动 Eupho 服务端", allow_abbrev=False
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("config.toml"),
        help="配置文件路径（默认：当前目录下的 config.toml）",
    )
    parser.add_argument(
        "--init", action="store_true", help="一次性初始化独立空库和原件目录"
    )
    parser.add_argument(
        "--init-admin",
        action="store_true",
        help="交互式创建首位管理员；与 --init 合用时先初始化存储",
    )
    parser.add_argument(
        "--upgrade-storage",
        action="store_true",
        help="停服后将重写库从版本 1–5 升至 6，不启动服务",
    )
    args = parser.parse_args(argv)
    if args.upgrade_storage and (args.init or args.init_admin):
        parser.error("--upgrade-storage 不能与初始化选项合用")
    try:
        config = load_config(args.config)
    except FileNotFoundError:
        parser.error(
            f"找不到配置文件 {args.config}，请复制 deploy/config.example.toml 或用 --config 指定路径"
        )
    except PermissionError:
        parser.error(f"无法读取配置文件 {args.config}：权限不足")
    except IsADirectoryError:
        parser.error(f"配置文件路径 {args.config} 指向目录，请指定文件")
    except UnicodeDecodeError:
        parser.error(f"配置文件 {args.config} 不是有效的 UTF-8 文本")
    except tomllib.TOMLDecodeError as exc:
        parser.error(
            f"配置文件 {args.config} 存在 TOML 语法错误：第 {exc.lineno} 行，第 {exc.colno} 列"
        )
    except ValidationError as exc:
        parser.error(
            f"配置文件 {args.config} 校验失败：\n{describe_config_errors(exc)}"
        )
    except OSError, ValueError:
        parser.error(f"无法加载配置文件 {args.config}，请检查文件和配置内容")

    service = app
    if config.storage is None:
        if (
            args.init
            or args.init_admin
            or args.upgrade_storage
            or config.auth.registration_enabled
        ):
            parser.error("启用业务需要配置 [storage]")
    else:
        if args.init_admin and not sys.stdin.isatty():
            parser.error("请在交互式终端中初始化管理员；未执行存储操作")
        try:
            db = open_database(
                config.storage,
                args.config.resolve().parent,
                initialize=args.init,
                upgrade=args.upgrade_storage,
            )
        except (psycopg.Error, OSError, ValueError) as exc:
            # 连接错误可能包含凭据或内部路径，不打印原始异常。
            parser.error(
                f"存储操作失败（{type(exc).__name__}），请检查独立数据库、初始化状态和目录绑定"
            )
        if args.upgrade_storage:
            print(f"重写库存储版本已就绪：{db.instance_id}")
            return
        if args.init:
            print(f"实例已初始化：{db.instance_id}", flush=True)
        if args.init_admin:
            try:
                _init_admin(db)
            except InstanceChanged:
                parser.error(
                    "数据库实例或版本已变化；停止操作，核对数据库与原件目录绑定后再继续"
                )
            except (
                psycopg.Error,
                OSError,
                ValueError,
                EOFError,
                KeyboardInterrupt,
            ) as exc:
                parser.error(
                    f"未确认管理员创建成功（{type(exc).__name__}）。存储已初始化，"
                    "请检查终端、账号输入及管理员是否已存在。如需重试，使用相同配置，仅执行 --init-admin。"
                )
        if args.init or args.init_admin:
            return
        try:
            with db.writer() as owned:
                serve(
                    create_app(
                        owned,
                        config.auth,
                        legacy_data_api=config.server.legacy_data_api,
                    ),
                    config.server,
                )
        except psycopg.Error, InstanceChanged:
            parser.error("无法取得或维持实例写入资格，请核对现有服务")
        return
    serve(service, config.server)


def serve(service: EuphoAPI, settings: ServerConfig) -> None:
    uvicorn.run(
        service,
        host=settings.host,
        port=settings.port,
        access_log=False,
        proxy_headers=False,
    )


if __name__ == "__main__":
    main()

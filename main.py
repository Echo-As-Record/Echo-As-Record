import argparse
import sys
from getpass import getpass
from pathlib import Path
from typing import Literal
from uuid import UUID

import psycopg
import uvicorn
from fastapi import APIRouter, Request, Response
from pydantic import UUID7, BaseModel, Field

from auth import STORAGE_NOT_CONFIGURED, build_auth_router, create_admin
from config import AuthConfig, load_config
from database import Database, open_database
from errors import EarAPI, problem_responses, register_error_handlers
from raw_api import router as raw_router
from request_limits import RequestLimits

MOCK_INSTANCE_ID = UUID("019f24f4-3000-7c9d-8cfe-0c28ea8fbc24")
API_PREFIX = "/api/dev0-1"
core = APIRouter(tags=["核心"])


class InfoResponse(BaseModel):
    """客户端在认证前读取的服务信息。"""

    instance_id: UUID7 = Field(
        description="正常模式为持久实例标识；Mock 仅为共享占位值。"
    )
    server_version: str = Field(
        description="服务端软件版本，不用于协议协商。", examples=["0.1.0"]
    )
    api_versions: list[str] = Field(
        description="支持的协议版本，顺序无关。客户端按自身偏好精确匹配。",
        examples=[["dev0-1"]],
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
        api_versions=["dev0-1"],
        mode="normal" if db else "mock",
    )


class HealthResponse(BaseModel):
    status: Literal["ok"] = Field(description="服务端状态。")


@core.get("/health/live", summary="健康检查", response_description="服务正常")
def live() -> HealthResponse:
    """无需认证，可安全重试。只检查 HTTP 进程，不探测数据库或文件系统。"""
    return HealthResponse(status="ok")


def create_app(db: Database | None, auth: AuthConfig) -> EarAPI:
    service = EarAPI(
        responses=problem_responses(),
        title="Ear 服务端 API",
        description="通过 /info 确认实例和模式。"
        + (
            ""
            if db
            else " 当前为 Mock 文档实例，业务请求返回 503，请勿发送凭据或个人数据。"
        ),
        version="0.1.0",
    )
    service.state.database = db
    service.add_middleware(
        RequestLimits, upload_limit=db.max_upload_bytes if db else None
    )
    register_error_handlers(service)
    service.include_router(core)
    business = APIRouter(
        prefix=API_PREFIX,
        responses=problem_responses(STORAGE_NOT_CONFIGURED) if not db else {},
    )
    business.include_router(build_auth_router(auth))
    business.include_router(raw_router)
    service.include_router(business)
    return service


# 直接导入不会加载本机配置、访问数据库或启用业务写入。
app = create_app(None, AuthConfig())


def _init_admin(db: Database) -> None:
    if not sys.stdin.isatty():
        raise ValueError("请在交互式终端中初始化管理员")
    username = input("管理员用户名：")
    password = getpass("密码：")
    if password != getpass("确认密码："):
        raise ValueError("两次密码不一致")
    user = create_admin(db, username, password)
    print(f"管理员已创建，用户编号：{user.id}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="启动 Ear 服务端")
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("config.toml"),
        help="配置文件路径（默认：当前目录下的 config.toml）",
    )
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument(
        "--init", action="store_true", help="一次性初始化独立空库和原件目录"
    )
    actions.add_argument(
        "--init-admin", action="store_true", help="交互式创建首位管理员"
    )
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
    except FileNotFoundError:
        parser.error(
            f"找不到配置文件 {args.config}，请复制 config.example.toml 或用 --config 指定路径"
        )
    except OSError, ValueError:
        parser.error(
            f"无法加载配置文件 {args.config}，请检查文件权限、TOML 语法和配置项"
        )

    service = app
    if config.storage is None:
        if args.init or args.init_admin or config.auth.registration_enabled:
            parser.error("启用业务需要配置 [storage]")
    else:
        try:
            db = open_database(
                config.storage, args.config.resolve().parent, initialize=args.init
            )
            if args.init:
                print(f"实例已初始化：{db.instance_id}")
                return
            if args.init_admin:
                _init_admin(db)
                return
            service = create_app(db, config.auth)
        except (psycopg.Error, OSError, ValueError, EOFError) as exc:
            # 连接错误可能包含凭据或内部路径，不打印原始异常。
            parser.error(
                f"操作失败（{type(exc).__name__}），请检查独立数据库、初始化状态、目录绑定和账号输入"
            )
    uvicorn.run(
        service,
        host=config.server.host,
        port=config.server.port,
        access_log=False,
        proxy_headers=False,
    )


if __name__ == "__main__":
    main()
